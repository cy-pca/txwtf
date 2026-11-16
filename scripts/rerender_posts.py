#!/usr/bin/env python3
"""
Re-render stored ``content_html`` with the current renderer.

Posts (and, with ``--include-dms``, plaintext direct messages) render their
HTML once, at create/update time, and store it on the row. When the renderer
changes -- for example the emoji shortcode boundary fix that stops
``14:50:47`` from becoming ``14<img class="custom-emoji" ...>47`` -- rows that
were rendered before the change keep the old output until somebody re-renders
them. This script does that:

* ``emoji_mapping`` is rebuilt from the emoji table (``build_emoji_mapping``).
* ``url_mapping`` is rebuilt from the post's *existing* shortlinks
  (``PostLink`` / ``ShortenedUrl`` rows). No new short links are created; use
  ``scripts/rerender_posts_with_shortlinks.py`` for that.
* ``render_content_html(content, url_mapping, emoji_mapping)`` is called and
  the result written back only when it differs from what is stored.
* ``content`` (the raw text) is never modified. Deleted rows are skipped, and
  so are direct messages in end-to-end-encrypted conversations.

Usage:
    # Preview (no writes) across every post
    python scripts/rerender_posts.py --dry-run

    # Only rows hit by the timestamp/emoji bug: stored HTML contains a
    # rendered emoji AND the raw text has a shortcode glued to a digit.
    python scripts/rerender_posts.py --only-broken-emoji --dry-run
    python scripts/rerender_posts.py --only-broken-emoji

    # Narrow the selection
    python scripts/rerender_posts.py --post-ids 2015,2016
    python scripts/rerender_posts.py --since 2026-08-01
    python scripts/rerender_posts.py --username tfx

    # Also re-render plaintext direct messages (E2EE conversations skipped;
    # not combinable with --post-ids)
    python scripts/rerender_posts.py --include-dms --only-broken-emoji

In production (same pattern as .github/workflows/backfill-shortlinks.yml):
    docker exec txwtf-prod-backend python /app/scripts/rerender_posts.py --dry-run
    docker exec txwtf-prod-backend python /app/scripts/rerender_posts.py

Environment:
    TXWTF_DB_URL (falling back to TXWTF_API_DB_URL / TXWTF_API_DATABASE_URL)
    selects the database. Without any of them the local ./txwtf-data.db
    SQLite file is used when it exists.

Exit status is 1 when any row failed to process, 0 otherwise.
"""

import argparse
import asyncio
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import func, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)

# Substrings that mark a rendered emoji in stored HTML: image emojis are
# ``<img class="custom-emoji">``, standard glyphs ``<span class="emoji">``.
EMOJI_MARKERS = ('class="custom-emoji"', 'class="emoji"')

# The OLD, boundary-less shortcode shape with a digit glued to either side --
# exactly what the pre-fix renderer mis-parsed inside timestamps ("14:50:47")
# and ratios ("16:9:"). Deliberately NOT the fixed EMOJI_PATTERN: we want to
# find what the old renderer matched, not what the new one does.
DIGIT_ADJACENT_SHORTCODE = re.compile(
    r"(?<=\d):[a-zA-Z0-9_+-]{1,64}:|:[a-zA-Z0-9_+-]{1,64}:(?=\d)"
)

_SNIPPET = 160


def _database_url() -> str:
    """Resolve the database URL from the environment (or a local SQLite file)."""
    for var in ("TXWTF_DB_URL", "TXWTF_API_DB_URL", "TXWTF_API_DATABASE_URL"):
        value = os.environ.get(var)
        if value:
            return value

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db_path = os.path.join(project_root, "txwtf-data.db")
    if os.path.exists(db_path):
        logger.info(f"Using SQLite database: {db_path}")
        return f"sqlite+aiosqlite:///{db_path}"
    raise RuntimeError(
        "No database URL configured. Set the TXWTF_DB_URL environment variable."
    )


async def get_engine() -> AsyncEngine:
    """Get database engine from environment or default."""
    return create_async_engine(_database_url(), echo=False)


def has_digit_adjacent_shortcode(content: Optional[str]) -> bool:
    """True when ``content`` has a ``:name:`` run glued to a digit."""
    return bool(content) and DIGIT_ADJACENT_SHORTCODE.search(content) is not None


def looks_emoji_broken(content: Optional[str], content_html: Optional[str]) -> bool:
    """Heuristic for rows mangled by the pre-boundary emoji pattern.

    The stored HTML must contain a rendered emoji and the raw content must
    have a shortcode-shaped run touching a digit (``14:50:47``). Either alone
    is normal; together they are the timestamp bug.
    """
    if not content_html or not any(m in content_html for m in EMOJI_MARKERS):
        return False
    return has_digit_adjacent_shortcode(content)


def _snip(text: Optional[str]) -> str:
    text = text or ""
    return text if len(text) <= _SNIPPET else text[:_SNIPPET] + "..."


async def build_post_url_mapping(session: AsyncSession, post_id: int) -> Dict[str, str]:
    """``original_url -> /l/<code>`` for the post's existing short links.

    Reads the ``PostLink`` association (what ``process_post_links`` writes)
    and, for older rows, ``ShortenedUrl.post_id``. Nothing is created.
    """
    from txwtf.core.links import get_post_links
    from txwtf.core.model import ShortenedUrl

    mapping: Dict[str, str] = {}
    for link in await get_post_links(session, post_id):
        mapping.setdefault(link.original_url, f"/l/{link.short_code}")

    legacy = await session.exec(
        select(ShortenedUrl).where(ShortenedUrl.post_id == post_id)
    )
    for link in legacy.all():
        mapping.setdefault(link.original_url, f"/l/{link.short_code}")
    return mapping


async def rerender_post(session: AsyncSession, post: Any, dry_run: bool) -> bool:
    """Re-render one post. Returns True when ``content_html`` differs.

    In dry-run mode the difference is only logged; otherwise the new HTML is
    staged on the session (the caller commits per batch).
    """
    from txwtf.core.social import build_emoji_mapping, render_content_html

    if not post.content:
        return False

    url_mapping = await build_post_url_mapping(session, post.id)
    emoji_mapping = await build_emoji_mapping(session, post.content)
    new_html = render_content_html(post.content, url_mapping or None, emoji_mapping)

    if new_html == post.content_html:
        logger.debug(f"Post {post.id}: content_html unchanged")
        return False

    verb = "would update" if dry_run else "updating"
    logger.info(f"Post {post.id}: {verb} content_html")
    logger.debug(f"  Old: {_snip(post.content_html)}")
    logger.debug(f"  New: {_snip(new_html)}")
    if not dry_run:
        post.content_html = new_html
        session.add(post)
    return True


async def rerender_direct_message(
    session: AsyncSession, message: Any, dry_run: bool
) -> bool:
    """Re-render one plaintext DM. Mirrors ``send_direct_message`` (no URL map)."""
    from txwtf.core.social import build_emoji_mapping, render_content_html

    if not message.content:
        return False

    emoji_mapping = await build_emoji_mapping(session, message.content)
    new_html = render_content_html(message.content, emoji_mapping=emoji_mapping)

    if new_html == message.content_html:
        logger.debug(f"DirectMessage {message.id}: content_html unchanged")
        return False

    verb = "would update" if dry_run else "updating"
    logger.info(f"DirectMessage {message.id}: {verb} content_html")
    logger.debug(f"  Old: {_snip(message.content_html)}")
    logger.debug(f"  New: {_snip(new_html)}")
    if not dry_run:
        message.content_html = new_html
        session.add(message)
    return True


async def _resolve_user_id(session: AsyncSession, username: str) -> int:
    from txwtf.core.model import User

    result = await session.exec(select(User.id).where(User.username == username))
    user_id = result.first()
    if user_id is None:
        raise RuntimeError(f"No user named {username!r}")
    return user_id


def _emoji_marker_filter(column):
    return or_(*[column.contains(marker) for marker in EMOJI_MARKERS])


async def _iter_batches(
    session: AsyncSession, model, conditions: Sequence[Any], batch_size: int
) -> AsyncIterator[List[Any]]:
    """Keyset-paginate ``model`` by id.

    Offset pagination would skip rows here: with ``--only-broken-emoji`` the
    SQL prefilter stops matching a row as soon as it is fixed, so the next
    offset would jump over still-broken rows.
    """
    last_id = 0
    while True:
        statement = (
            select(model)
            .where(*conditions, model.id > last_id)
            .order_by(model.id)
            .limit(batch_size)
        )
        rows = (await session.exec(statement)).all()
        if not rows:
            return
        # Read the cursor before handing the batch out: the caller commits,
        # and touching an expired row afterwards would trigger a lazy reload.
        last_id = rows[-1].id
        yield rows


async def _count(session: AsyncSession, model, conditions: Sequence[Any]) -> int:
    statement = select(func.count()).select_from(model).where(*conditions)
    return (await session.exec(statement)).one()


async def _process_batch(
    session: AsyncSession,
    rows: Sequence[Any],
    rerender,
    stats: Dict[str, int],
    prefix: str,
    label: str,
    dry_run: bool,
    only_broken_emoji: bool,
) -> None:
    """Re-render one batch of rows inside one transaction.

    A row that raises aborts the whole batch: the transaction is rolled back
    (on PostgreSQL every statement after a failed one would otherwise error
    with "current transaction is aborted"), nothing from the batch is written
    or counted, the error is counted once, and processing continues with the
    next batch. The script is idempotent, so re-running it after fixing the
    cause picks the batch up again.
    """
    counts = {"updated": 0, "unchanged": 0, "skipped": 0}
    row = None
    try:
        for row in rows:
            if not row.content:
                counts["skipped"] += 1
                continue
            if only_broken_emoji and not looks_emoji_broken(
                row.content, row.content_html
            ):
                counts["skipped"] += 1
                continue
            if await rerender(session, row, dry_run):
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        if not dry_run:
            await session.commit()
    except Exception as exc:
        row_id = getattr(row, "id", "?")
        logger.error(
            f"Error in a batch of {len(rows)} {label}s (at {label} {row_id}): {exc}; "
            "rolled back, nothing from this batch was written"
        )
        stats["errors"] += 1
        await session.rollback()
        return
    for key, value in counts.items():
        stats[f"{prefix}_{key}"] += value


async def run_rerender(
    engine: AsyncEngine,
    dry_run: bool = False,
    since: Optional[datetime] = None,
    post_ids: Optional[List[int]] = None,
    username: Optional[str] = None,
    only_broken_emoji: bool = False,
    batch_size: int = 100,
    include_dms: bool = False,
) -> Dict[str, int]:
    """Re-render the selected posts (and optionally DMs). Returns statistics."""
    from txwtf.core.model import Conversation, DirectMessage, Post

    stats = {
        "posts_selected": 0,
        "posts_updated": 0,
        "posts_unchanged": 0,
        "posts_skipped": 0,
        "dms_selected": 0,
        "dms_updated": 0,
        "dms_unchanged": 0,
        "dms_skipped": 0,
        "dms_skipped_encrypted": 0,
        "errors": 0,
    }

    # expire_on_commit=False: rows are logged/inspected after each per-batch
    # commit, and an expired attribute would lazy-load outside the greenlet.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        user_id = await _resolve_user_id(session, username) if username else None

        # ---- posts ---------------------------------------------------------
        conditions: List[Any] = [Post.deleted == False]  # noqa: E712
        if since is not None:
            conditions.append(Post.created_at >= since)
        if post_ids:
            conditions.append(Post.id.in_(post_ids))
        if user_id is not None:
            conditions.append(Post.user_id == user_id)
        if only_broken_emoji:
            # Cheap SQL prefilter; the digit-adjacency check runs in Python.
            conditions.append(_emoji_marker_filter(Post.content_html))

        total = await _count(session, Post, conditions)
        stats["posts_selected"] = total
        logger.info(f"Processing {total} posts (dry_run={dry_run})")

        processed = 0
        async for posts in _iter_batches(session, Post, conditions, batch_size):
            await _process_batch(
                session,
                posts,
                rerender_post,
                stats,
                "posts",
                "post",
                dry_run,
                only_broken_emoji,
            )
            processed += len(posts)
            logger.info(f"Processed {min(processed, total)}/{total} posts...")

        # ---- direct messages -----------------------------------------------
        if include_dms:
            dm_conditions: List[Any] = [
                DirectMessage.deleted == False,  # noqa: E712
                Conversation.is_encrypted == False,  # noqa: E712
            ]
            if since is not None:
                dm_conditions.append(DirectMessage.created_at >= since)
            if user_id is not None:
                dm_conditions.append(DirectMessage.sender_id == user_id)
            if only_broken_emoji:
                dm_conditions.append(_emoji_marker_filter(DirectMessage.content_html))

            # Report how many rows live in E2EE conversations; those are never
            # touched (their content is hidden at cutover anyway). This is a
            # database-wide count, independent of the run's filters.
            encrypted_total = (
                await session.exec(
                    select(func.count())
                    .select_from(DirectMessage)
                    .join(
                        Conversation, Conversation.id == DirectMessage.conversation_id
                    )
                    .where(Conversation.is_encrypted == True)  # noqa: E712
                )
            ).one()
            stats["dms_skipped_encrypted"] = encrypted_total

            join_conditions = dm_conditions
            total = (
                await session.exec(
                    select(func.count())
                    .select_from(DirectMessage)
                    .join(
                        Conversation, Conversation.id == DirectMessage.conversation_id
                    )
                    .where(*join_conditions)
                )
            ).one()
            stats["dms_selected"] = total
            logger.info(
                f"Processing {total} direct messages ({encrypted_total} messages "
                "live in encrypted conversations and are never touched)"
            )

            processed = 0
            last_id = 0
            while True:
                statement = (
                    select(DirectMessage)
                    .join(
                        Conversation, Conversation.id == DirectMessage.conversation_id
                    )
                    .where(*join_conditions, DirectMessage.id > last_id)
                    .order_by(DirectMessage.id)
                    .limit(batch_size)
                )
                messages = (await session.exec(statement)).all()
                if not messages:
                    break
                next_last_id = messages[-1].id
                await _process_batch(
                    session,
                    messages,
                    rerender_direct_message,
                    stats,
                    "dms",
                    "DM",
                    dry_run,
                    only_broken_emoji,
                )
                processed += len(messages)
                last_id = next_last_id
                logger.info(f"Processed {min(processed, total)}/{total} DMs...")

    return stats


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Re-render stored content_html for posts (and DMs) with the "
        "current renderer, e.g. after an emoji/link rendering fix."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without saving to database",
    )
    parser.add_argument(
        "--post-ids",
        type=str,
        help="Comma-separated list of specific post IDs to process",
    )
    parser.add_argument(
        "--since",
        type=str,
        help="Only process rows created on/after this date (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--username",
        type=str,
        help="Only process posts (and DMs) authored by this username",
    )
    parser.add_argument(
        "--only-broken-emoji",
        action="store_true",
        help=(
            "Restrict to rows whose stored content_html contains a rendered "
            "emoji and whose raw content has a shortcode glued to a digit "
            "(the 14:50:47 timestamp bug)"
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Number of rows to process per batch/commit (default: 100)",
    )
    parser.add_argument(
        "--include-dms",
        action="store_true",
        help=(
            "Also re-render plaintext direct messages; messages in "
            "end-to-end-encrypted conversations are skipped. Cannot be "
            "combined with --post-ids, which selects posts only"
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose/debug logging (shows old/new HTML snippets)",
    )
    args = parser.parse_args(argv)

    if args.batch_size < 1:
        parser.error("--batch-size must be >= 1")
    if args.include_dms and args.post_ids:
        parser.error(
            "--post-ids selects posts only and cannot be combined with "
            "--include-dms (which would re-render every plaintext DM)"
        )

    args.since_dt = None
    if args.since:
        try:
            # created_at is timezone-aware (timestamptz on PostgreSQL); asyncpg
            # rejects a naive datetime for it, so pin the cut-off to UTC.
            args.since_dt = datetime.strptime(args.since, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            parser.error(f"Invalid date format: {args.since}. Use YYYY-MM-DD")

    args.post_id_list = None
    if args.post_ids:
        try:
            args.post_id_list = [int(x.strip()) for x in args.post_ids.split(",")]
        except ValueError:
            parser.error(
                f"Invalid post IDs: {args.post_ids}. Use comma-separated integers"
            )
    return args


async def _main_async(args: argparse.Namespace) -> Dict[str, int]:
    engine = await get_engine()
    try:
        return await run_rerender(
            engine,
            dry_run=args.dry_run,
            since=args.since_dt,
            post_ids=args.post_id_list,
            username=args.username,
            only_broken_emoji=args.only_broken_emoji,
            batch_size=args.batch_size,
            include_dms=args.include_dms,
        )
    finally:
        await engine.dispose()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    logger.info("=" * 60)
    logger.info("Post content_html Re-render Script")
    logger.info("=" * 60)
    if args.dry_run:
        logger.info("DRY RUN MODE - No changes will be saved")
    if args.only_broken_emoji:
        logger.info("Restricting to rows with the digit/emoji shortcode bug")

    stats = asyncio.run(_main_async(args))

    logger.info("=" * 60)
    logger.info("Re-render Complete")
    logger.info(f"  Posts selected: {stats['posts_selected']}")
    logger.info(f"  Posts updated: {stats['posts_updated']}")
    logger.info(f"  Posts unchanged: {stats['posts_unchanged']}")
    logger.info(f"  Posts skipped (filter/no content): {stats['posts_skipped']}")
    if args.include_dms:
        logger.info(f"  DMs selected: {stats['dms_selected']}")
        logger.info(f"  DMs updated: {stats['dms_updated']}")
        logger.info(f"  DMs unchanged: {stats['dms_unchanged']}")
        logger.info(f"  DMs skipped (filter/no content): {stats['dms_skipped']}")
        logger.info(
            f"  DMs in encrypted conversations (never touched): "
            f"{stats['dms_skipped_encrypted']}"
        )
    logger.info(f"  Errors: {stats['errors']}")
    logger.info("=" * 60)

    if args.dry_run and (stats["posts_updated"] or stats["dms_updated"]):
        logger.info("Run without --dry-run to apply these changes.")

    return 1 if stats["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
