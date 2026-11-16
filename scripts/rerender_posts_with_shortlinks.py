#!/usr/bin/env python3
"""
Migration script to re-render existing posts with short links.

This script processes all posts in the database and:
1. Creates short links for any URLs found in post content
2. Re-renders the content_html with short links in the href attributes

Usage:
    # Dry run (preview changes without saving)
    python scripts/rerender_posts_with_shortlinks.py --dry-run
    
    # Process all posts
    python scripts/rerender_posts_with_shortlinks.py
    
    # Process posts since a specific date
    python scripts/rerender_posts_with_shortlinks.py --since 2025-01-01
    
    # Process specific post IDs
    python scripts/rerender_posts_with_shortlinks.py --post-ids 123,456,789

Environment:
    Set TXWTF_DB_URL to your database connection string, or the script
    will use the default SQLite database.
"""

import asyncio
import argparse
import logging
import sys
import os
from datetime import datetime
from typing import List, Optional

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlmodel import select, func
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine, AsyncEngine

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


async def get_engine() -> AsyncEngine:
    """Get database engine from environment or default."""
    db_url = os.environ.get('TXWTF_DB_URL')
    
    if not db_url:
        # Try to find local SQLite database
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        db_path = os.path.join(project_root, 'txwtf-data.db')
        if os.path.exists(db_path):
            db_url = f"sqlite+aiosqlite:///{db_path}"
            logger.info(f"Using SQLite database: {db_path}")
        else:
            raise RuntimeError("No database URL configured. Set TXWTF_DB_URL environment variable.")
    
    engine = create_async_engine(db_url, echo=False)
    return engine


async def process_post(
    session: AsyncSession,
    post,
    dry_run: bool = False,
) -> tuple[bool, int]:
    """
    Process a single post and update its content_html with short links.
    
    Returns:
        Tuple of (was_updated, num_links_created)
    """
    from txwtf.core.links import process_post_links, find_urls_in_text
    from txwtf.core.social import build_emoji_mapping, render_content_html
    
    # Skip posts with no content
    if not post.content:
        return False, 0
    
    # Find URLs in the content
    urls = find_urls_in_text(post.content)
    if not urls:
        return False, 0
    
    logger.debug(f"Post {post.id}: Found {len(urls)} URLs")
    
    # Process links and create short URLs
    shortened_urls = await process_post_links(
        session=session,
        post_id=post.id,
        content=post.content,
        user_id=post.user_id,
    )
    
    if not shortened_urls:
        return False, 0
    
    # Build URL mapping
    url_mapping = {}
    for url in shortened_urls:
        short_url = f"/l/{url.short_code}"
        url_mapping[url.original_url] = short_url
    
    # Re-render content HTML with short links. The emoji mapping must be
    # passed too, otherwise a post that used custom emojis would be
    # re-rendered with its :shortcodes: turned back into literal text.
    emoji_mapping = await build_emoji_mapping(session, post.content)
    new_content_html = render_content_html(post.content, url_mapping, emoji_mapping)
    
    # Check if content_html actually changed
    if new_content_html == post.content_html:
        logger.debug(f"Post {post.id}: content_html unchanged")
        return False, len(shortened_urls)
    
    if dry_run:
        logger.info(f"Post {post.id}: Would update content_html with {len(url_mapping)} short links")
        logger.debug(f"  Old: {post.content_html[:200]}...")
        logger.debug(f"  New: {new_content_html[:200]}...")
    else:
        post.content_html = new_content_html
        session.add(post)
    
    return True, len(shortened_urls)


async def run_migration(
    dry_run: bool = False,
    since: Optional[datetime] = None,
    post_ids: Optional[List[int]] = None,
    batch_size: int = 100,
) -> dict:
    """
    Run the migration to re-render posts with short links.
    
    Args:
        dry_run: If True, preview changes without saving
        since: Only process posts created after this date
        post_ids: Only process these specific post IDs
        batch_size: Number of posts to process per batch
        
    Returns:
        Statistics dictionary
    """
    from txwtf.core.model import Post
    
    engine = await get_engine()
    
    stats = {
        'total_posts': 0,
        'posts_updated': 0,
        'posts_skipped': 0,
        'links_created': 0,
        'errors': 0,
    }
    
    async with AsyncSession(engine) as session:
        # Count total posts to process
        count_query = select(func.count()).select_from(Post).where(Post.deleted == False)
        if since:
            count_query = count_query.where(Post.created_at >= since)
        if post_ids:
            count_query = count_query.where(Post.id.in_(post_ids))
        
        result = await session.exec(count_query)
        total_count = result.one()
        stats['total_posts'] = total_count
        
        logger.info(f"Processing {total_count} posts (dry_run={dry_run})")
        
        # Process posts in batches
        offset = 0
        while True:
            query = select(Post).where(Post.deleted == False)
            if since:
                query = query.where(Post.created_at >= since)
            if post_ids:
                query = query.where(Post.id.in_(post_ids))
            query = query.order_by(Post.id).offset(offset).limit(batch_size)
            
            result = await session.exec(query)
            posts = result.all()
            
            if not posts:
                break
            
            for post in posts:
                try:
                    updated, links = await process_post(session, post, dry_run)
                    if updated:
                        stats['posts_updated'] += 1
                        stats['links_created'] += links
                    else:
                        stats['posts_skipped'] += 1
                except Exception as e:
                    logger.error(f"Error processing post {post.id}: {e}")
                    stats['errors'] += 1
            
            if not dry_run:
                await session.commit()
            
            offset += batch_size
            logger.info(f"Processed {min(offset, total_count)}/{total_count} posts...")
    
    await engine.dispose()
    return stats


def main():
    parser = argparse.ArgumentParser(
        description='Re-render existing posts with short links in content_html'
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Preview changes without saving to database'
    )
    parser.add_argument(
        '--since',
        type=str,
        help='Only process posts created after this date (YYYY-MM-DD)'
    )
    parser.add_argument(
        '--post-ids',
        type=str,
        help='Comma-separated list of specific post IDs to process'
    )
    parser.add_argument(
        '--batch-size',
        type=int,
        default=100,
        help='Number of posts to process per batch (default: 100)'
    )
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Enable verbose/debug logging'
    )
    
    args = parser.parse_args()
    
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    
    # Parse date
    since = None
    if args.since:
        try:
            since = datetime.strptime(args.since, '%Y-%m-%d')
        except ValueError:
            logger.error(f"Invalid date format: {args.since}. Use YYYY-MM-DD")
            sys.exit(1)
    
    # Parse post IDs
    post_ids = None
    if args.post_ids:
        try:
            post_ids = [int(x.strip()) for x in args.post_ids.split(',')]
        except ValueError:
            logger.error(f"Invalid post IDs: {args.post_ids}. Use comma-separated integers")
            sys.exit(1)
    
    logger.info("=" * 60)
    logger.info("Post Short Link Migration Script")
    logger.info("=" * 60)
    
    if args.dry_run:
        logger.info("DRY RUN MODE - No changes will be saved")
    
    stats = asyncio.run(run_migration(
        dry_run=args.dry_run,
        since=since,
        post_ids=post_ids,
        batch_size=args.batch_size,
    ))
    
    logger.info("=" * 60)
    logger.info("Migration Complete")
    logger.info(f"  Total posts processed: {stats['total_posts']}")
    logger.info(f"  Posts updated: {stats['posts_updated']}")
    logger.info(f"  Posts skipped (no links/no changes): {stats['posts_skipped']}")
    logger.info(f"  Short links created: {stats['links_created']}")
    logger.info(f"  Errors: {stats['errors']}")
    logger.info("=" * 60)
    
    if args.dry_run and stats['posts_updated'] > 0:
        logger.info("\nRun without --dry-run to apply these changes.")


if __name__ == '__main__':
    main()
