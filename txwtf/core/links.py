"""
URL Shortening and Link Preview service.

This module provides URL shortening functionality with:
- Short code generation
- Click tracking and analytics
- OpenGraph/Twitter Card metadata fetching
- Link preview generation
"""

import re
import secrets
import string
import logging
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Tuple
from urllib.parse import urlparse

from sqlmodel import select, func
from sqlmodel.ext.asyncio.session import AsyncSession
from bs4 import BeautifulSoup

from .model import ShortenedUrl, LinkClick, PostLink
from .net_guard import assert_safe_url, safe_get

logger = logging.getLogger(__name__)

# Response-body caps for outbound fetches of user-supplied URLs. Metadata pages
# only need enough HTML to hold the <head>; images are capped to match the
# 10 MiB OG-image ceiling enforced below.
MAX_METADATA_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_OG_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB

# Follow a small number of redirects, re-validating each hop against the SSRF
# guard so a public URL cannot 30x-redirect into internal infrastructure.
MAX_FETCH_REDIRECTS = 3

# Regex pattern to find URLs in text
# Captures full URL including path, query string, and fragment
URL_PATTERN = re.compile(
    r"https?://"  # http:// or https://
    r"(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,63}\.?|"  # domain (up to 63 char TLDs)
    r"localhost|"  # localhost...
    r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})"  # ...or ip
    r"(?::\d+)?"  # optional port
    r"(?:/[^\s]*)?",  # optional path (everything after domain until whitespace)
    re.IGNORECASE,
)

# Characters used for generating short codes
SHORT_CODE_CHARS = string.ascii_letters + string.digits

# Default short code length
SHORT_CODE_LENGTH = 8


def generate_short_code(length: int = SHORT_CODE_LENGTH) -> str:
    """Generate a random short code for a URL."""
    return "".join(secrets.choice(SHORT_CODE_CHARS) for _ in range(length))


def extract_domain(url: str) -> Optional[str]:
    """Extract the domain from a URL."""
    try:
        parsed = urlparse(url)
        return parsed.netloc.lower()
    except Exception:
        return None


def find_urls_in_text(text: str) -> List[Tuple[str, int]]:
    """
    Find all URLs in text and return them with their positions.

    Returns:
        List of (url, position) tuples
    """
    urls = []
    for match in URL_PATTERN.finditer(text):
        urls.append((match.group(0), match.start()))
    return urls


async def create_shortened_url(
    session: AsyncSession,
    original_url: str,
    user_id: Optional[int] = None,
    post_id: Optional[int] = None,
    fetch_metadata: bool = True,
) -> ShortenedUrl:
    """
    Create a shortened URL.

    If a shortened URL for the same original URL already exists for this user,
    returns the existing one instead of creating a duplicate.

    Args:
        session: Database session
        original_url: The URL to shorten
        user_id: ID of user creating the link (optional)
        post_id: ID of post the link appears in (optional)
        fetch_metadata: Whether to fetch OpenGraph metadata

    Returns:
        The created or existing ShortenedUrl
    """
    # Check if this URL was already shortened by this user
    existing_query = select(ShortenedUrl).where(
        ShortenedUrl.original_url == original_url, ShortenedUrl.user_id == user_id
    )
    result = await session.exec(existing_query)
    existing = result.first()

    if existing:
        return existing

    # Generate a unique short code
    short_code = generate_short_code()

    # Check for collision (unlikely but possible)
    for _ in range(10):  # Try up to 10 times
        collision_check = await session.exec(
            select(ShortenedUrl).where(ShortenedUrl.short_code == short_code)
        )
        if collision_check.first() is None:
            break
        short_code = generate_short_code()

    # Create the shortened URL
    shortened = ShortenedUrl(
        short_code=short_code,
        original_url=original_url,
        domain=extract_domain(original_url),
        user_id=user_id,
        post_id=post_id,
    )

    session.add(shortened)
    await session.flush()

    # Optionally fetch metadata in background
    if fetch_metadata:
        try:
            await fetch_url_metadata(session, shortened)
        except Exception as e:
            logger.warning(f"Failed to fetch metadata for {original_url}: {e}")
            shortened.metadata_fetch_error = str(e)[:512]

    return shortened


async def get_shortened_url_by_code(
    session: AsyncSession,
    short_code: str,
    include_disabled: bool = False,
) -> Optional[ShortenedUrl]:
    """Get a shortened URL by its short code.

    Args:
        session: Database session
        short_code: The short code to look up
        include_disabled: If True, also return disabled (deleted) links
    """
    if include_disabled:
        result = await session.exec(
            select(ShortenedUrl).where(ShortenedUrl.short_code == short_code)
        )
    else:
        result = await session.exec(
            select(ShortenedUrl).where(
                ShortenedUrl.short_code == short_code, ShortenedUrl.enabled == True
            )
        )
    return result.first()


async def get_shortened_url_by_id(
    session: AsyncSession, url_id: int
) -> Optional[ShortenedUrl]:
    """Get a shortened URL by its ID."""
    result = await session.exec(select(ShortenedUrl).where(ShortenedUrl.id == url_id))
    return result.first()


async def delete_shortened_url(
    session: AsyncSession,
    url_id: int,
    user_id: int,
) -> bool:
    """
    Delete (disable) a shortened URL.

    Only the owner can delete their links.

    Args:
        session: Database session
        url_id: ID of the link to delete
        user_id: ID of the user requesting deletion

    Returns:
        True if deleted, False if not found or not owned
    """
    result = await session.exec(
        select(ShortenedUrl).where(
            ShortenedUrl.id == url_id,
            ShortenedUrl.user_id == user_id,
        )
    )
    url = result.first()

    if not url:
        return False

    url.enabled = False
    session.add(url)
    await session.commit()

    logger.info(f"User {user_id} deleted link {url_id} ({url.short_code})")
    return True


def is_internal_short_link(url: str, base_domains: Optional[List[str]] = None) -> bool:
    """
    Check if a URL is an internal short link that shouldn't be re-shortened.

    Args:
        url: The URL to check
        base_domains: List of domains to consider internal (default: tx.wtf, localhost)

    Returns:
        True if this is an internal short link
    """
    if base_domains is None:
        base_domains = ["tx.wtf", "localhost", "127.0.0.1"]

    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
        # Remove port if present
        domain_no_port = domain.split(":")[0]

        # Handle relative URLs (no scheme, no netloc) - e.g., "/l/abc123"
        if not parsed.scheme and not parsed.netloc:
            # Relative URL - check if path starts with /l/
            return url.startswith("/l/")

        # Check if it's one of our domains
        is_our_domain = any(
            domain_no_port == d or domain_no_port.endswith("." + d)
            for d in base_domains
        )

        if not is_our_domain:
            return False

        # Check if path starts with /l/ (short link pattern)
        path = parsed.path
        return path.startswith("/l/")

    except Exception:
        return False


async def record_click(
    session: AsyncSession,
    shortened_url: ShortenedUrl,
    user_id: Optional[int] = None,
    referrer: Optional[str] = None,
    user_agent: Optional[str] = None,
    remote_addr: Optional[str] = None,
    country_code: Optional[str] = None,
) -> LinkClick:
    """
    Record a click on a shortened URL.

    Updates the click count and last clicked timestamp on the URL,
    and creates a LinkClick record for detailed analytics.
    """
    # Update URL statistics
    shortened_url.click_count += 1
    shortened_url.last_clicked_at = datetime.now(timezone.utc)

    # Create click record
    click = LinkClick(
        shortened_url_id=shortened_url.id,
        user_id=user_id,
        referrer=referrer[:2048] if referrer else None,
        user_agent=user_agent[:1024] if user_agent else None,
        remote_addr=remote_addr,
        country_code=country_code,
    )

    session.add(click)
    await session.flush()

    return click


async def get_user_links(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
    search: Optional[str] = None,
) -> Tuple[List[ShortenedUrl], int]:
    """
    Get all shortened URLs created by a user.

    Args:
        session: Database session
        user_id: User ID
        limit: Maximum number of results
        offset: Pagination offset
        search: Optional search query to filter by URL, title, or description

    Returns:
        Tuple of (list of ShortenedUrl, total count)
    """
    from sqlmodel import or_

    # Build base filters
    base_filter = ShortenedUrl.user_id == user_id

    # Add search filter if provided
    if search:
        search_pattern = f"%{search}%"
        search_filter = or_(
            ShortenedUrl.original_url.ilike(search_pattern),
            ShortenedUrl.og_title.ilike(search_pattern),
            ShortenedUrl.og_description.ilike(search_pattern),
            ShortenedUrl.domain.ilike(search_pattern),
            ShortenedUrl.short_code.ilike(search_pattern),
        )
        combined_filter = base_filter & search_filter
    else:
        combined_filter = base_filter

    # Get total count
    count_query = select(func.count()).select_from(ShortenedUrl).where(combined_filter)
    count_result = await session.exec(count_query)
    total = count_result.one()

    # Get paginated results
    query = (
        select(ShortenedUrl)
        .where(combined_filter)
        .order_by(ShortenedUrl.created_at.desc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(query)
    links = result.all()

    return list(links), total


async def get_link_clicks(
    session: AsyncSession,
    shortened_url_id: int,
    limit: int = 100,
    offset: int = 0,
) -> Tuple[List[LinkClick], int]:
    """
    Get click records for a shortened URL.

    Returns:
        Tuple of (list of LinkClick, total count)
    """
    # Get total count
    count_query = (
        select(func.count())
        .select_from(LinkClick)
        .where(LinkClick.shortened_url_id == shortened_url_id)
    )
    count_result = await session.exec(count_query)
    total = count_result.one()

    # Get paginated results
    query = (
        select(LinkClick)
        .where(LinkClick.shortened_url_id == shortened_url_id)
        .order_by(LinkClick.clicked_at.desc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(query)
    clicks = result.all()

    return list(clicks), total


async def fetch_url_metadata(
    session: AsyncSession, shortened_url: ShortenedUrl, timeout: float = 10.0
) -> bool:
    """
    Fetch OpenGraph and Twitter Card metadata for a URL.

    Updates the shortened_url object with the fetched metadata.

    Returns:
        True if metadata was successfully fetched
    """
    try:
        # SSRF guard: validate the destination (and every redirect hop) before
        # issuing a request, cap the response size, and bound the timeout.
        assert_safe_url(shortened_url.original_url)
        response = await safe_get(
            shortened_url.original_url,
            max_bytes=MAX_METADATA_BYTES,
            timeout=timeout,
            max_redirects=MAX_FETCH_REDIRECTS,
            headers={"User-Agent": "Mozilla/5.0 (compatible; LinkPreviewBot/1.0)"},
        )
        response.raise_for_status()

        # Parse HTML
        soup = BeautifulSoup(response.text, "html.parser")

        # Extract OpenGraph metadata
        og_title = None
        og_description = None
        og_image = None
        og_site_name = None
        og_type = None

        # Try OpenGraph tags first
        for meta in soup.find_all("meta", property=True):
            prop = meta.get("property", "").lower()
            content = meta.get("content", "")

            if prop == "og:title":
                og_title = content
            elif prop == "og:description":
                og_description = content
            elif prop == "og:image":
                og_image = content
            elif prop == "og:site_name":
                og_site_name = content
            elif prop == "og:type":
                og_type = content

        # Try Twitter Card tags as fallback
        for meta in soup.find_all("meta", attrs={"name": True}):
            name = meta.get("name", "").lower()
            content = meta.get("content", "")

            if name == "twitter:title" and not og_title:
                og_title = content
            elif name == "twitter:description" and not og_description:
                og_description = content
            elif name == "twitter:image" and not og_image:
                og_image = content

        # Fallback to regular HTML elements
        if not og_title:
            title_tag = soup.find("title")
            if title_tag:
                og_title = title_tag.get_text().strip()

        if not og_description:
            desc_meta = soup.find("meta", attrs={"name": "description"})
            if desc_meta:
                og_description = desc_meta.get("content", "")

        # Update the shortened URL
        shortened_url.og_title = og_title[:512] if og_title else None
        shortened_url.og_description = og_description[:2048] if og_description else None
        shortened_url.og_image_url = og_image[:2048] if og_image else None
        shortened_url.og_site_name = og_site_name[:256] if og_site_name else None
        shortened_url.og_type = og_type[:64] if og_type else None
        shortened_url.metadata_fetched = True
        shortened_url.metadata_fetched_at = datetime.now(timezone.utc)
        shortened_url.metadata_fetch_error = None

        return True

    except Exception as e:
        shortened_url.metadata_fetched = True
        shortened_url.metadata_fetched_at = datetime.now(timezone.utc)
        shortened_url.metadata_fetch_error = str(e)[:512]
        logger.warning(
            f"Failed to fetch metadata for {shortened_url.original_url}: {e}"
        )
        return False


async def download_og_image(
    image_url: str,
    timeout: float = 15.0,
) -> Optional[Tuple[bytes, str, str]]:
    """
    Download an OpenGraph image from a URL.

    Args:
        image_url: The URL of the image to download
        timeout: Request timeout in seconds

    Returns:
        Tuple of (image_data, mime_type, filename) or None if download fails
    """
    try:
        # SSRF guard: validate the destination (and every redirect hop), cap the
        # download size (aborts mid-stream once the limit is passed), and bound
        # the timeout.
        assert_safe_url(image_url)
        response = await safe_get(
            image_url,
            max_bytes=MAX_OG_IMAGE_BYTES,
            timeout=timeout,
            max_redirects=MAX_FETCH_REDIRECTS,
            headers={"User-Agent": "Mozilla/5.0 (compatible; LinkPreviewBot/1.0)"},
        )
        response.raise_for_status()

        # Get content type
        content_type = response.headers.get("content-type", "image/jpeg")
        # Extract just the mime type without charset etc
        mime_type = content_type.split(";")[0].strip()

        # Validate it's actually an image
        if not mime_type.startswith("image/"):
            logger.warning(f"OG image URL returned non-image content type: {mime_type}")
            return None

        # Get filename from URL or generate one
        parsed = urlparse(image_url)
        path_parts = parsed.path.split("/")
        filename = path_parts[-1] if path_parts else "og_image"
        if not filename or len(filename) > 128:
            # Generate filename based on mime type
            ext_map = {
                "image/jpeg": "jpg",
                "image/png": "png",
                "image/gif": "gif",
                "image/webp": "webp",
            }
            ext = ext_map.get(mime_type, "jpg")
            filename = f"og_image.{ext}"

        # Size is already capped to MAX_OG_IMAGE_BYTES by safe_get above.
        content = response.content

        return (content, mime_type, filename)

    except Exception as e:
        logger.warning(f"Failed to download OG image from {image_url}: {e}")
        return None


async def process_post_links(
    session: AsyncSession,
    post_id: int,
    content: str,
    user_id: int,
    internal_domains: Optional[List[str]] = None,
) -> List[ShortenedUrl]:
    """
    Process all URLs in a post's content.

    Creates shortened URLs for each link and associates them with the post.
    Internal short links (e.g., /l/abc123) are skipped to avoid redundant shortening.

    Args:
        session: Database session
        post_id: ID of the post
        content: Post content text
        user_id: ID of user who created the post
        internal_domains: List of domains to consider internal (for filtering)

    Returns:
        List of created/existing ShortenedUrl objects
    """
    urls_with_positions = find_urls_in_text(content)
    shortened_urls = []

    for url, position in urls_with_positions:
        # Skip internal short links to avoid redundant shortening
        if is_internal_short_link(url, internal_domains):
            logger.debug(f"Skipping internal short link: {url}")
            continue
        # Create or get shortened URL
        shortened = await create_shortened_url(
            session=session,
            original_url=url,
            user_id=user_id,
            post_id=(
                post_id
                if not any(s.post_id == post_id for s in shortened_urls)
                else None
            ),
            fetch_metadata=True,
        )

        # Create PostLink association
        existing_link = await session.exec(
            select(PostLink).where(
                PostLink.post_id == post_id, PostLink.shortened_url_id == shortened.id
            )
        )
        if existing_link.first() is None:
            post_link = PostLink(
                post_id=post_id,
                shortened_url_id=shortened.id,
                position=position,
            )
            session.add(post_link)

        shortened_urls.append(shortened)

    return shortened_urls


async def get_post_links(
    session: AsyncSession,
    post_id: int,
) -> List[ShortenedUrl]:
    """Get all shortened URLs associated with a post."""
    query = (
        select(ShortenedUrl)
        .join(PostLink)
        .where(PostLink.post_id == post_id)
        .order_by(PostLink.position)
    )

    result = await session.exec(query)
    return list(result.all())


def replace_urls_with_short_links(
    content: str,
    url_mapping: Dict[str, str],
) -> str:
    """
    Replace URLs in content with their shortened versions.

    Args:
        content: Original content
        url_mapping: Dict mapping original URLs to short URLs

    Returns:
        Content with URLs replaced
    """
    result = content
    for original_url, short_url in url_mapping.items():
        result = result.replace(original_url, short_url)
    return result
