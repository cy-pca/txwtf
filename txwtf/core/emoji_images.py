"""This instance's own copies of custom emoji images.

A custom emoji made from an image URL -- every emoji a Slack export brings in
(``import_slack_emojis``), and any a user creates from a link -- names an image
on somebody else's server. ``GET /social/emojis/{id}/image`` used to redirect
there, which breaks every browser client on another origin:
emoji.slack-edge.com sends no ``Access-Control-Allow-Origin``, so a client that
reads a picture's pixels (nicotina's wasm build, or any canvas or WebGL
renderer) cannot use it.

So the image is copied once into the storage backend uploads go to, and the
endpoint serves those bytes itself, with this instance's CORS and cache
headers. ``Emoji.source_url`` keeps where the image came from and ``Emoji.url``
becomes :func:`emoji_image_path`. An emoji not copied yet is copied on its
first image request, so the endpoint never sends a browser off-site;
``txwtf copy-emoji-images`` (:func:`copy_remote_emoji_images`) copies all of
them at once.

Each download is bounded the way every fetch of a user-supplied URL is
(:mod:`txwtf.core.net_guard`): http(s) only, every address the host and each
redirect hop resolves to must be public, the body is capped while it streams,
and there is a timeout. The bytes must be a PNG, GIF, JPEG or WebP by their
magic number, and the Content-Type served is the detected one, never the remote
server's.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

import httpx
from sqlalchemy import update
from sqlmodel import and_, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import Emoji
from txwtf.core.net_guard import (
    NetGuardError,
    ResponseTooLargeError,
    UnsafeURLError,
    safe_get,
)
from txwtf.core.storage import (
    StoredFile,
    detect_upload_content_type,
    get_storage_backend,
)

logger = logging.getLogger(__name__)

# Slack caps a custom emoji at 128 KB; the cap here leaves room for an
# animated GIF from elsewhere while keeping one emoji from costing much.
MAX_EMOJI_IMAGE_BYTES = 2 * 1024 * 1024
EMOJI_FETCH_TIMEOUT = 10.0
# The whole download, every hop and the body included. httpx's timeout is per
# operation, so a server dribbling bytes could otherwise hold an image request
# open far longer than EMOJI_FETCH_TIMEOUT.
EMOJI_FETCH_DEADLINE = 20.0
# A CDN may redirect once or twice; each hop is re-checked by safe_get.
EMOJI_FETCH_MAX_REDIRECTS = 3
EMOJI_FETCH_USER_AGENT = "Mozilla/5.0 (compatible; txwtf-emoji-copy/1.0)"
# Downloads in flight at once during an import or a backfill.
EMOJI_FETCH_CONCURRENCY = 8
# After a failed copy, an image request waits this long before trying again,
# so a broken source URL is not refetched on every request for it.
EMOJI_FETCH_RETRY_AFTER = timedelta(minutes=10)
# Images one Slack import downloads. Names it already has are skipped, so
# running the import again carries on where the last one stopped.
MAX_IMPORT_IMAGES = 1000

# The image types an emoji may be, with the extension its stored copy gets.
EMOJI_IMAGE_TYPES: Dict[str, str] = {
    "image/png": "png",
    "image/gif": "gif",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}


class EmojiImageError(Exception):
    """An emoji's image could not be copied or read.

    ``retry_after`` (seconds) is set when trying again later may help.
    """

    def __init__(self, message: str, retry_after: Optional[int] = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class EmojiImage:
    """An emoji image's bytes, as served."""

    data: bytes
    mime_type: str
    sha256: str

    @property
    def etag(self) -> str:
        return f'"{self.sha256}"'


@dataclass
class FetchedImage:
    """A downloaded image that passed every check."""

    data: bytes
    mime_type: str


def emoji_image_path(emoji_id: int) -> str:
    """The URL this instance serves an emoji's image at."""
    return f"/social/emojis/{int(emoji_id)}/image"


def is_remote_url(url: Optional[str]) -> bool:
    """Whether ``url`` is an absolute http(s) URL, i.e. not one of ours."""
    return bool(url) and url.strip().lower().startswith(("http://", "https://"))


def remote_source(emoji: Emoji) -> Optional[str]:
    """The off-site URL an emoji's image is copied from, or ``None``."""
    if is_remote_url(emoji.source_url):
        return emoji.source_url
    if is_remote_url(emoji.url):
        return emoji.url
    return None


def is_unchanged_image_url(emoji: Emoji, image_url: Optional[str]) -> bool:
    """Whether an edit's ``image_url`` is just the emoji's current image.

    An edit form shows ``url`` -- after a copy, this instance's own path -- and
    sends it back with the other fields, so that value (or the source it was
    copied from) means "leave the image alone", not "change it".
    """
    if not image_url:
        return False
    current = {emoji.url, emoji.source_url}
    if emoji.id is not None:
        current.add(emoji_image_path(emoji.id))
    return image_url in current


def set_image_source(emoji: Emoji, image_url: Optional[str]) -> None:
    """Point an emoji at a new image URL, dropping its copy of the old one.

    The new image is copied on its first request, or by
    ``txwtf copy-emoji-images``. The old copy stays in storage; nothing else
    is removed from storage when an emoji changes either.
    """
    emoji.url = image_url or None
    emoji.source_url = image_url or None
    emoji.image_storage_key = None
    emoji.image_mime_type = None
    emoji.image_sha256 = None
    emoji.image_fetch_attempted_at = None
    emoji.image_fetch_error = None


def sniff_emoji_image_type(data: bytes) -> Optional[str]:
    """The image type ``data`` is by its magic number, if an emoji may be it."""
    mime = detect_upload_content_type(data)
    return mime if mime in EMOJI_IMAGE_TYPES else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    # SQLite hands back naive datetimes for timezone-aware columns.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _short(message: str) -> str:
    return message if len(message) <= 256 else message[:253] + "..."


# =============================================================================
# Download
# =============================================================================


async def fetch_emoji_image(
    url: str, *, client: Optional[httpx.AsyncClient] = None
) -> FetchedImage:
    """Download an emoji image, or raise :class:`EmojiImageError` saying why.

    ``client`` is for tests; by default safe_get makes its own.
    """
    try:
        response = await asyncio.wait_for(
            safe_get(
                url,
                max_bytes=MAX_EMOJI_IMAGE_BYTES,
                timeout=EMOJI_FETCH_TIMEOUT,
                max_redirects=EMOJI_FETCH_MAX_REDIRECTS,
                headers={"User-Agent": EMOJI_FETCH_USER_AGENT},
                client=client,
            ),
            EMOJI_FETCH_DEADLINE,
        )
    except asyncio.TimeoutError as exc:
        raise EmojiImageError(
            f"download timed out after {EMOJI_FETCH_DEADLINE:g} s"
        ) from exc
    except UnsafeURLError as exc:
        raise EmojiImageError(f"refused: {exc}") from exc
    except ResponseTooLargeError as exc:
        raise EmojiImageError(
            f"image is larger than {MAX_EMOJI_IMAGE_BYTES} bytes"
        ) from exc
    except (NetGuardError, httpx.HTTPError, OSError, ValueError) as exc:
        reason = str(exc) or exc.__class__.__name__
        raise EmojiImageError(f"download failed: {reason}") from exc

    if response.status_code != 200:
        raise EmojiImageError(f"download failed: HTTP {response.status_code}")
    data = response.content
    if not data:
        raise EmojiImageError("download failed: empty response")
    mime_type = sniff_emoji_image_type(data)
    if mime_type is None:
        raise EmojiImageError("not a PNG, GIF, JPEG or WebP image")
    return FetchedImage(data=data, mime_type=mime_type)


async def fetch_emoji_images(
    urls: Iterable[str], *, concurrency: int = EMOJI_FETCH_CONCURRENCY
) -> Dict[str, Union[FetchedImage, EmojiImageError]]:
    """Download several images at once, each URL once.

    Maps every URL to its image, or to the error that stopped it.
    """
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(url: str):
        async with gate:
            try:
                return url, await fetch_emoji_image(url)
            except EmojiImageError as exc:
                return url, exc
            except Exception as exc:  # noqa: BLE001 -- reported, not fatal
                logger.exception("Unexpected error downloading emoji image %s", url)
                return url, EmojiImageError(
                    f"download failed: {exc.__class__.__name__}"
                )

    pairs = await asyncio.gather(*(one(url) for url in dict.fromkeys(urls)))
    return dict(pairs)


# =============================================================================
# Storage
# =============================================================================


async def store_emoji_image(
    image: FetchedImage, name: str, user_id: Optional[int]
) -> StoredFile:
    """Put an image's bytes in the storage backend; raises EmojiImageError."""
    try:
        storage = get_storage_backend()
    except RuntimeError as exc:
        raise EmojiImageError("storage backend is not initialized") from exc
    extension = EMOJI_IMAGE_TYPES[image.mime_type]
    try:
        return await storage.store(
            image.data,
            f"emoji_{name}.{extension}",
            image.mime_type,
            user_id or 0,
            metadata={"purpose": "emoji"},
        )
    except Exception as exc:  # noqa: BLE001 -- backend-specific failures
        logger.exception("Could not store the image for emoji %s", name)
        raise EmojiImageError(
            f"could not store image: {exc.__class__.__name__}"
        ) from exc


def _same_state(emoji_id: int, source: str, expected_key: Optional[str]):
    """Rows still pointing at ``source`` with the copy we saw (or none).

    Guards a write that follows a slow download: if the owner changed the
    image or another request copied it meanwhile, the write matches nothing.
    """
    key_clause = (
        Emoji.image_storage_key.is_(None)
        if expected_key is None
        else Emoji.image_storage_key == expected_key
    )
    return and_(
        Emoji.id == emoji_id,
        key_clause,
        or_(
            Emoji.source_url == source,
            and_(Emoji.source_url.is_(None), Emoji.url == source),
        ),
    )


async def _record_copy(
    session: AsyncSession,
    emoji_id: int,
    source: str,
    stored: StoredFile,
    mime_type: str,
    expected_key: Optional[str],
) -> bool:
    """Point the emoji at its stored copy. False when its state moved on."""
    result = await session.exec(
        update(Emoji)
        .where(_same_state(emoji_id, source, expected_key))
        .values(
            url=emoji_image_path(emoji_id),
            source_url=source,
            image_storage_key=stored.storage_key,
            image_mime_type=mime_type,
            image_sha256=stored.checksum,
            image_fetch_attempted_at=_now(),
            image_fetch_error=None,
        )
    )
    await session.commit()
    return result.rowcount == 1


async def _record_failure(
    session: AsyncSession,
    emoji_id: int,
    source: str,
    error: str,
    expected_key: Optional[str],
) -> None:
    await session.exec(
        update(Emoji)
        .where(_same_state(emoji_id, source, expected_key))
        .values(image_fetch_attempted_at=_now(), image_fetch_error=_short(error))
    )
    await session.commit()


# =============================================================================
# One emoji: serve, copying first if needed
# =============================================================================


def _retry_wait(emoji: Emoji, now: datetime) -> Optional[int]:
    """Seconds left before a failed copy may be tried again, else None."""
    attempted = _aware(emoji.image_fetch_attempted_at)
    if not emoji.image_fetch_error or attempted is None:
        return None
    remaining = attempted + EMOJI_FETCH_RETRY_AFTER - now
    if remaining.total_seconds() <= 0:
        return None
    return max(1, int(remaining.total_seconds()))


async def copy_emoji_image(session: AsyncSession, emoji: Emoji) -> EmojiImage:
    """Download an emoji's remote image now and store this instance's copy.

    Raises :class:`EmojiImageError` (after recording it on the emoji) when the
    image can't be copied. If the emoji changed while the download ran, the
    image is still returned for this request but not recorded.
    """
    source = remote_source(emoji)
    if source is None:
        raise EmojiImageError("emoji has no remote image to copy")
    emoji_id, name = emoji.id, emoji.name
    owner_id = emoji.owner_user_id or emoji.added_by_user_id
    expected_key = emoji.image_storage_key
    retry_after = int(EMOJI_FETCH_RETRY_AFTER.total_seconds())

    # End the read transaction before downloading, so a slow remote server
    # never holds one of the pool's database connections.
    await session.commit()
    try:
        image = await fetch_emoji_image(source)
        stored = await store_emoji_image(image, name, owner_id)
    except EmojiImageError as exc:
        logger.warning("Could not copy emoji %s from %s: %s", emoji_id, source, exc)
        await _record_failure(session, emoji_id, source, str(exc), expected_key)
        await session.refresh(emoji)
        exc.retry_after = retry_after
        raise

    if await _record_copy(
        session, emoji_id, source, stored, image.mime_type, expected_key
    ):
        logger.info("Copied emoji %s (%s) from %s", emoji_id, name, source)
    else:
        # Another request copied it first, or its owner changed it: drop this
        # copy rather than leave it orphaned in storage.
        try:
            await get_storage_backend().delete(stored.storage_key)
        except Exception:  # noqa: BLE001 -- best effort
            logger.warning("Could not delete superseded copy %s", stored.storage_key)
    await session.refresh(emoji)
    return EmojiImage(image.data, image.mime_type, stored.checksum)


async def _copy_is_missing(storage: Any, key: str, error: Exception) -> bool:
    """Whether a failed read means the stored copy is gone (not a hiccup).

    The filesystem backend raises FileNotFoundError; S3 raises its client's
    own error, so ask the backend.
    """
    if isinstance(error, FileNotFoundError):
        return True
    try:
        return not await storage.exists(key)
    except Exception:  # noqa: BLE001 -- can't tell, so don't refetch
        return False


async def load_emoji_image(session: AsyncSession, emoji: Emoji) -> Optional[EmojiImage]:
    """The bytes to serve for an emoji's image, copying it first if needed.

    Returns ``None`` when the emoji has no image (a unicode emoji). Raises
    :class:`EmojiImageError` when it has one that can't be served now.
    """
    key = emoji.image_storage_key
    if key:
        try:
            storage = get_storage_backend()
        except RuntimeError as exc:
            raise EmojiImageError("storage backend is not initialized") from exc
        try:
            data = await storage.retrieve(key)
        except Exception as exc:  # noqa: BLE001 -- backend-specific failures
            if not await _copy_is_missing(storage, key, exc):
                logger.exception("Could not read emoji %s copy %s", emoji.id, key)
                raise EmojiImageError("could not read the stored image", 30) from exc
            # Lost from storage: fall through and copy it again.
            logger.warning("Emoji %s copy %s is missing from storage", emoji.id, key)
        else:
            mime_type = (
                emoji.image_mime_type
                or sniff_emoji_image_type(data)
                or "application/octet-stream"
            )
            sha256 = emoji.image_sha256 or hashlib.sha256(data).hexdigest()
            return EmojiImage(data, mime_type, sha256)

    if remote_source(emoji) is None:
        return None
    wait = _retry_wait(emoji, _now())
    if wait is not None:
        raise EmojiImageError(emoji.image_fetch_error, wait)
    return await copy_emoji_image(session, emoji)


class EmojiImageCopies:
    """Copies emoji images on their first request, one download per emoji.

    A feed shows the same emoji to everyone reading it, so right after a deploy
    many requests for one emoji that has no copy yet arrive together. They
    share a single download. It runs in its own task with its own database
    session: a client that hangs up doesn't cancel it for the others, and the
    requests' own sessions don't wait on the remote server.

    The social router makes one per app; it is not process-wide state. Between
    processes or nodes, the guarded write in ``_record_copy`` keeps one copy.
    """

    def __init__(self, engine: Any):
        self._engine = engine
        self._running: Dict[int, "asyncio.Task[Optional[EmojiImage]]"] = {}

    async def load(self, emoji_id: int) -> Optional[EmojiImage]:
        """The emoji's image, copied first if needed (see load_emoji_image)."""
        task = self._running.get(emoji_id)
        if task is None:
            task = asyncio.get_running_loop().create_task(self._load(emoji_id))
            self._running[emoji_id] = task
            task.add_done_callback(functools.partial(self._finished, emoji_id))
        return await asyncio.shield(task)

    def _finished(self, emoji_id: int, task: "asyncio.Task") -> None:
        if self._running.get(emoji_id) is task:
            del self._running[emoji_id]
        if not task.cancelled():
            # Mark the error retrieved: if every waiter hung up, nobody will.
            task.exception()

    async def _load(self, emoji_id: int) -> Optional[EmojiImage]:
        from txwtf.core.db import get_session, SYSTEM_USER_ID

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            emoji = await session.get(Emoji, emoji_id)
            if emoji is None or emoji.deleted or not emoji.enabled:
                return None
            return await load_emoji_image(session, emoji)


# =============================================================================
# Every emoji: the backfill behind ``txwtf copy-emoji-images``
# =============================================================================


def _needs_copy_conditions() -> List[Any]:
    """Enabled emojis whose image is still only off-site."""
    return [
        Emoji.deleted == False,  # noqa: E712
        Emoji.enabled == True,  # noqa: E712
        Emoji.image_storage_key.is_(None),
        or_(
            Emoji.url.ilike("http://%"),
            Emoji.url.ilike("https://%"),
            Emoji.source_url.ilike("http://%"),
            Emoji.source_url.ilike("https://%"),
        ),
    ]


async def copy_remote_emoji_images(
    session: AsyncSession,
    *,
    dry_run: bool = False,
    emoji_ids: Optional[Sequence[int]] = None,
    limit: Optional[int] = None,
    batch_size: int = 50,
    concurrency: int = EMOJI_FETCH_CONCURRENCY,
) -> Dict[str, Any]:
    """Copy every enabled emoji whose image is still off-site.

    Idempotent: an emoji that already has its copy is not selected again, so
    a second run only retries the ones that failed. A failure does not hold
    off this run the way it holds off image requests. With ``dry_run`` each
    image is downloaded and checked, but nothing is stored or written.

    Returns ``{"copied": [...], "failed": [...], "skipped": [...], "dry_run":
    bool}``, one entry per emoji with its ``id``, ``name`` and ``source_url``,
    plus ``bytes`` and ``content_type`` for a copy, ``error`` for a failure, or
    ``reason`` for one that changed while this ran and was left alone.
    """
    copied: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    conditions = _needs_copy_conditions()
    if emoji_ids:
        conditions.append(Emoji.id.in_(list(emoji_ids)))

    last_id = 0

    def done() -> int:
        return len(copied) + len(failed) + len(skipped)

    while limit is None or done() < limit:
        size = batch_size if limit is None else min(batch_size, limit - done())
        batch = list(
            (
                await session.exec(
                    select(Emoji)
                    .where(*conditions, Emoji.id > last_id)
                    .order_by(Emoji.id)
                    .limit(size)
                )
            ).all()
        )
        if not batch:
            break
        last_id = batch[-1].id
        # Plain values, then end the read transaction: the downloads below must
        # not hold a database connection, and committing may expire the rows.
        rows = [
            (
                emoji.id,
                emoji.name,
                emoji.owner_user_id or emoji.added_by_user_id,
                remote_source(emoji),
            )
            for emoji in batch
        ]
        await session.commit()

        fetched = await fetch_emoji_images(
            (source for _, _, _, source in rows), concurrency=concurrency
        )
        # Aliases share a source URL: store it once and point them all at it.
        stored_by_url: Dict[str, Union[StoredFile, EmojiImageError]] = {}

        for emoji_id, name, owner_id, source in rows:
            entry: Dict[str, Any] = {
                "id": emoji_id,
                "name": name,
                "source_url": source,
            }
            image = fetched[source]
            error = image if isinstance(image, EmojiImageError) else None
            if error is None and not dry_run:
                if source not in stored_by_url:
                    try:
                        stored_by_url[source] = await store_emoji_image(
                            image, name, owner_id
                        )
                    except EmojiImageError as exc:
                        stored_by_url[source] = exc
                stored = stored_by_url[source]
                if isinstance(stored, EmojiImageError):
                    error = stored
                elif not await _record_copy(
                    session, emoji_id, source, stored, image.mime_type, None
                ):
                    # An image request copied it, or its owner changed it,
                    # while this batch downloaded.
                    entry["reason"] = "changed while copying; left as it is"
                    skipped.append(entry)
                    continue
            if error is not None:
                entry["error"] = str(error)
                failed.append(entry)
                if not dry_run:
                    await _record_failure(session, emoji_id, source, str(error), None)
                continue
            entry["bytes"] = len(image.data)
            entry["content_type"] = image.mime_type
            copied.append(entry)

    return {
        "copied": copied,
        "failed": failed,
        "skipped": skipped,
        "dry_run": dry_run,
    }
