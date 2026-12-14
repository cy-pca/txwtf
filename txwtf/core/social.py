"""
TX.WTF Social Media Module

This module provides core business logic for social media functionality:
- Posts (create, read, update, delete)
- Reactions (likes with emojis)
- Hashtags and mentions
- Follows
- Direct messages
- Timelines
- File attachments

All operations emit events for real-time updates via WebSocket.

Usage:
    from txwtf.core.social import (
        create_post, get_post, delete_post,
        add_reaction, remove_reaction,
        follow_user, unfollow_user,
        get_home_timeline, get_public_timeline,
    )
"""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import math
import os
import re
import socket
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse

import nh3
from bs4 import BeautifulSoup, NavigableString

from sqlalchemy.exc import DBAPIError, IntegrityError, NoResultFound
from sqlmodel import Session, select, func, or_, and_, col, delete, insert
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import (
    Post,
    PostVisibility,
    Reaction,
    Emoji,
    Tag,
    PostTag,
    Mention,
    Follow,
    PostView,
    Conversation,
    ConversationParticipant,
    DirectMessage,
    UserFile,
    PostAttachment,
    DMAttachment,
    User,
    UserBlock,
    StorageBackendType,
    UserEmblem,
    NotificationType,
    PostTip,
    PostUnlock,
    PostPromotion,
    DMUnlock,
    DMReaction,
    SystemLog,
    Notification,
    PostGoneReason,
    GroupAssociation,
)
from txwtf.core.events import (
    TxEvent,
    EventType,
    EventCategory,
    get_event_bus,
)
from txwtf.core.codes import ErrorCode, PermissionCode, SystemLogEventCode
from txwtf.core import emoji_images
from txwtf.core.errors import SocialError
from txwtf.core.upload_access import upload_url_for

logger = logging.getLogger(__name__)


# Import authorize_database_session lazily to avoid circular import
def _get_authorize_database_session():
    from txwtf.core import authorize_database_session

    return authorize_database_session


def _get_session_user():
    from txwtf.core import get_session_user

    return get_session_user


def _get_create_notification():
    from txwtf.core.notification import create_notification

    return create_notification
    return get_session_user


def _get_resolve_user_avatar_url():
    from txwtf.core import resolve_user_avatar_url

    return resolve_user_avatar_url


# =============================================================================
# Outbound-request safety (SSRF guard)
# =============================================================================


def assert_safe_public_url(url: str) -> None:
    """SSRF guard for server-side fetches of user-supplied URLs.

    Requires an ``http``/``https`` URL whose host resolves *only* to publicly
    routable unicast addresses. Raises :class:`SocialError` (``InvalidInput``)
    when the scheme is unsupported, the host cannot be resolved, or any
    resolved address is private, loopback, link-local, reserved, multicast,
    unspecified, or otherwise not globally routable (e.g. cloud metadata
    endpoints like ``169.254.169.254``).

    Callers must invoke this before issuing a request to a URL that originated
    from user input, and should additionally disable redirect-following (a
    redirect can point at an internal address after this check passes) and
    bound the response size/timeout.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SocialError(ErrorCode.InvalidInput, "URL scheme must be http or https")
    host = parsed.hostname
    if not host:
        raise SocialError(ErrorCode.InvalidInput, "URL has no host")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addrinfos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise SocialError(ErrorCode.InvalidInput, f"Could not resolve host: {host}")
    if not addrinfos:
        raise SocialError(ErrorCode.InvalidInput, f"Could not resolve host: {host}")

    for info in addrinfos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            raise SocialError(
                ErrorCode.InvalidInput, "URL resolved to an invalid address"
            )
        # Re-check IPv4-mapped IPv6 addresses against the embedded IPv4 so
        # tricks like http://[::ffff:169.254.169.254]/ can't slip through.
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
            or not ip.is_global
        ):
            raise SocialError(
                ErrorCode.InvalidInput,
                "URL resolves to a non-public address and is not allowed",
            )


# =============================================================================
# Exceptions
# =============================================================================


class PostNotFoundError(SocialError):
    """Post not found."""

    def __init__(self, post_id: int):
        super().__init__(ErrorCode.PostNotFound, f"Post {post_id} not found")


class PostAccessDeniedError(SocialError):
    """Access to post denied."""

    def __init__(self, post_id: int):
        super().__init__(ErrorCode.PostAccessDenied, f"Access denied to post {post_id}")


class ConversationNotFoundError(SocialError):
    """Conversation not found."""

    def __init__(self, conversation_id: int):
        super().__init__(
            ErrorCode.ConversationNotFound, f"Conversation {conversation_id} not found"
        )


class PostTipInvalidAmountError(SocialError):
    """Tip amount is not a positive value."""

    def __init__(self, amount):
        super().__init__(
            ErrorCode.PostTipInvalidAmount,
            f"Invalid tip amount: {amount}",
        )


class PostTipSelfTipError(SocialError):
    """A user attempted to tip their own post."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostTipSelfTip,
            f"Cannot tip your own post {post_id}",
        )


class PostTipInsufficientBalanceError(SocialError):
    """The tipper does not have enough scrip to cover the tip."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostTipInsufficientBalance,
            f"Insufficient scrip balance to tip post {post_id}",
        )


class PostTipAlreadyTippedError(SocialError):
    """The user has already tipped this post."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostTipAlreadyTipped,
            f"You have already tipped post {post_id}",
        )


class PostUnlockInvalidPriceError(SocialError):
    """Paid-content price is not a positive value."""

    def __init__(self, price):
        super().__init__(
            ErrorCode.PostUnlockInvalidPrice,
            f"Invalid paid-content price: {price}",
        )


class PostUnlockNotPaidError(SocialError):
    """The post is not paid content and cannot be unlocked."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostUnlockNotPaid,
            f"Post {post_id} is not paid content",
        )


class PostUnlockSelfUnlockError(SocialError):
    """A user attempted to unlock their own post."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostUnlockSelfUnlock,
            f"You already own post {post_id}",
        )


class PostUnlockInsufficientBalanceError(SocialError):
    """The buyer does not have enough scrip to unlock the post."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostUnlockInsufficientBalance,
            f"Insufficient scrip balance to unlock post {post_id}",
        )


class PostUnlockAlreadyUnlockedError(SocialError):
    """The user has already unlocked this post."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostUnlockAlreadyUnlocked,
            f"You have already unlocked post {post_id}",
        )


class PostPromotionInvalidTierError(SocialError):
    """The requested promotion tier is not a recognized tier."""

    def __init__(self, tier):
        super().__init__(
            ErrorCode.PostPromotionInvalidTier,
            f"Invalid promotion tier: {tier}",
        )


class PostPromotionInsufficientBalanceError(SocialError):
    """The promoter does not have enough scrip to buy the promotion."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostPromotionInsufficientBalance,
            f"Insufficient scrip balance to promote post {post_id}",
        )


class PostPromotionNotAuthorError(SocialError):
    """Only the post's author may promote (or cancel a promotion on) it."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostPromotionNotAuthor,
            f"Only the author can promote post {post_id}",
        )


class PostPromotionNotFoundError(SocialError):
    """The post has no active promotion."""

    def __init__(self, post_id: int):
        super().__init__(
            ErrorCode.PostPromotionNotFound,
            f"Post {post_id} has no active promotion",
        )


class DMMessageNotFoundError(SocialError):
    """The direct message does not exist or is not visible to the user."""

    def __init__(self, message_id: int):
        super().__init__(
            ErrorCode.DMMessageNotFound,
            f"Direct message {message_id} not found",
        )


class DMUnlockInvalidPriceError(SocialError):
    """Paid-message price is not a positive value."""

    def __init__(self, price):
        super().__init__(
            ErrorCode.DMUnlockInvalidPrice,
            f"Invalid paid-message price: {price}",
        )


class DMUnlockNotPaidError(SocialError):
    """The direct message is not paid content and cannot be unlocked."""

    def __init__(self, message_id: int):
        super().__init__(
            ErrorCode.DMUnlockNotPaid,
            f"Direct message {message_id} is not paid content",
        )


class DMUnlockSelfUnlockError(SocialError):
    """A user attempted to unlock their own direct message."""

    def __init__(self, message_id: int):
        super().__init__(
            ErrorCode.DMUnlockSelfUnlock,
            f"You already own direct message {message_id}",
        )


class DMUnlockInsufficientBalanceError(SocialError):
    """The buyer does not have enough scrip to unlock the message."""

    def __init__(self, message_id: int):
        super().__init__(
            ErrorCode.DMUnlockInsufficientBalance,
            f"Insufficient scrip balance to unlock direct message {message_id}",
        )


class DMUnlockAlreadyUnlockedError(SocialError):
    """The user has already unlocked this direct message."""

    def __init__(self, message_id: int):
        super().__init__(
            ErrorCode.DMUnlockAlreadyUnlocked,
            f"You have already unlocked direct message {message_id}",
        )


# =============================================================================
# Content Parsing
# =============================================================================

# Regex patterns for parsing content
# Use negative lookbehind (?<!&) to avoid matching HTML entities like &#x27;
# Hashtags may contain internal dashes (e.g. #culture-war), but not a leading
# or trailing dash: a word run, then zero or more "-word" segments.
HASHTAG_PATTERN = re.compile(r"(?<!&)#(\w+(?:-\w+)*)", re.UNICODE)
MENTION_PATTERN = re.compile(r"@(\w+)", re.UNICODE)
# Slack/Discord-style emoji shortcodes: :emoji_name:
# Names are letters, digits, underscores, plus and minus (1-64 chars).
#
# A shortcode only counts when it stands on its own: the opening colon must not
# be preceded by a word character and the closing colon must not be followed
# by one (``\w`` is Unicode-aware in str patterns, so letters, digits and
# underscores in any script are boundaries). Without that rule the ``:50:`` in
# a timestamp such as ``14:50:47`` was rendered as the custom emoji named
# ``50`` (the Slack import happily creates digit-only names). Standalone
# ``:50:``, adjacent shortcodes (``:a::b:``) and shortcodes wrapped in
# punctuation or HTML entities (``(:smile:)``, ``&quot;:smile:&quot;``) still
# match.
EMOJI_PATTERN = re.compile(r"(?<!\w):([a-zA-Z0-9_+-]{1,64}):(?!\w)")

# Reserved emoji name for the dislike/thumbs-down signal (POST_TYPES feature 7).
# Dislikes are stored as Reaction rows with this emoji but are kept out of the
# public reaction summary and counted separately via Post.dislike_count.
RESERVED_DISLIKE_EMOJI = "__dislike__"

# Emoji that represents the explicit positive-sentiment "like" (the heart shown
# by the frontend Like button). Only this reaction feeds Post.like_count, the
# positive axis of the net-sentiment score. Every reaction (heart or otherwise)
# still feeds Post.reaction_count, which is the engagement signal. This keeps
# scoring sentiment-aware: a 😢/😡 reaction counts as engagement but does NOT
# inflate the quality/like score the way a heart does (POST_TYPES feature 7).
LIKE_EMOJI = "heart"

# Default content-filter threshold and clamp bounds for a user's read_level.
# A post is hidden from a viewer when (like_count - dislike_count) < read_level,
# unless the post is promoted or authored by the viewer.
DEFAULT_READ_LEVEL = -3
MIN_READ_LEVEL = -100
MAX_READ_LEVEL = 100

# Allowed HTML tags and attributes for rich text content from Quill editor.
# This is the sanitization allowlist — anything not listed is stripped.
RICH_TEXT_ALLOWED_TAGS = {
    "p",
    "br",
    "strong",
    "em",
    "u",
    "s",
    "del",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "pre",
    "code",
    "ul",
    "ol",
    "li",
    "a",
    "img",
    "span",
    "sub",
    "sup",
}

RICH_TEXT_ALLOWED_ATTRIBUTES = {
    "a": {"href", "target"},
    "img": {"src", "alt", "width", "height"},
    "span": {"class", "style"},
    "p": {"style"},
    "h1": {"style"},
    "h2": {"style"},
    "h3": {"style"},
    "h4": {"style"},
    "h5": {"style"},
    "h6": {"style"},
    "strong": {"style"},
    "em": {"style"},
    "u": {"style"},
    "s": {"style"},
    "del": {"style"},
    "li": {"style"},
    "blockquote": {"style"},
    "pre": {"class"},
    "code": {"class"},
}

# Pattern for safe CSS color values: hex, rgb()/rgba(), hsl()/hsla(),
# or simple named colors (letters only). Rejects url(), expression(), etc.
_SAFE_COLOR_VALUE = re.compile(
    r"^(#[0-9a-fA-F]{3,8}"
    r"|rgba?\(\s*[\d.,\s%]+\)"
    r"|hsla?\(\s*[\d.,\s%]+\)"
    r"|[a-zA-Z]+)$"
)

# CSS style properties allowed through the sanitizer (currently only colors).
_ALLOWED_STYLE_PROPS = {"color", "background-color"}


def _filter_style_attribute(value: str) -> Optional[str]:
    """Filter a style attribute, keeping only whitelisted color properties.

    Returns the cleaned style string, or None to drop the attribute entirely.
    """
    kept = []
    for decl in value.split(";"):
        decl = decl.strip()
        if not decl or ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop = prop.strip().lower()
        val = val.strip()
        if prop not in _ALLOWED_STYLE_PROPS:
            continue
        if not _SAFE_COLOR_VALUE.match(val):
            continue
        kept.append(f"{prop}: {val}")
    return "; ".join(kept) if kept else None


def _attribute_filter(element: str, attribute: str, value: str) -> Optional[str]:
    """nh3 attribute_filter callback: filter style attributes safely."""
    if attribute == "style":
        return _filter_style_attribute(value)
    return value


def _strip_html_tags(content: str) -> str:
    """Strip all HTML tags from content, returning plain text.

    Uses a space separator between elements so adjacent block-level text
    nodes (e.g. ``<p>#tag</p><p>word</p>``) do not merge into ``#tagword``
    and produce spurious hashtags / mentions.
    """
    soup = BeautifulSoup(content, "html.parser")
    return soup.get_text(separator=" ")


def _is_rich_html(content: str) -> bool:
    """Check if content contains HTML tags (from Quill editor) vs plain text."""
    return bool(re.search(r"<[a-zA-Z][^>]*>", content))


def _normalize_quill_lists(content: str) -> str:
    """Convert Quill 2 list markup into semantic HTML.

    Quill 2 emits every list as ``<ol>`` and distinguishes the item kind
    with ``<li data-list="bullet|ordered|checked">``. Our sanitizer strips
    unknown attributes, so by the time the HTML reaches the renderer the
    ``data-list`` hint is gone and a bullet list looks identical to an
    ordered one. Rewrite each ``<ol>`` whose children are all bullets into
    a ``<ul>`` before sanitization, drop the editor-only ``ql-ui`` spans,
    and clean up the now-redundant ``data-list`` attribute on items.
    """
    # Fast path: nothing to rewrite unless Quill list markup is present. This
    # keeps ``sanitize_html`` cheap when it runs at read time on every profile,
    # stream and hashtag description (see ``sanitize_html_field``).
    lowered = content.lower()
    if "<ol" not in lowered and "data-list" not in lowered and "ql-ui" not in lowered:
        return content
    soup = BeautifulSoup(content, "html.parser")
    changed = False
    for ol in list(soup.find_all("ol")):
        items = ol.find_all("li", recursive=False)
        if items and all(
            (li.get("data-list") or "").lower() == "bullet" for li in items
        ):
            ol.name = "ul"
            changed = True
    for li in soup.find_all("li"):
        if li.has_attr("data-list"):
            del li["data-list"]
            changed = True
    for span in soup.find_all("span", class_="ql-ui"):
        span.decompose()
        changed = True
    return str(soup) if changed else content


def sanitize_html(content: str) -> str:
    """
    Sanitize HTML content using nh3.

    Allows only safe tags and attributes from Quill editor output.
    Strips everything else (scripts, event handlers, etc.).
    """
    return nh3.clean(
        _normalize_quill_lists(content),
        tags=RICH_TEXT_ALLOWED_TAGS,
        attributes=RICH_TEXT_ALLOWED_ATTRIBUTES,
        attribute_filter=_attribute_filter,
        link_rel="noopener noreferrer",
        url_schemes={"http", "https", "mailto"},
    )


def sanitize_html_field(value: Optional[str]) -> Optional[str]:
    """Sanitize an optional rich-text field such as a profile, stream or
    hashtag description.

    These fields are Quill HTML that the SPA injects with ``innerHTML``, so
    they get the same allow-list treatment as post content. ``None`` passes
    through untouched so "not provided" stays distinguishable from "empty".
    The sanitizer is idempotent, so it is safe to apply both when a value is
    written and again when it is read back (which also covers rows stored
    before sanitization existed).
    """
    if value is None:
        return None
    return sanitize_html(value)


def parse_hashtags(content: str) -> List[str]:
    """Extract hashtags from content. Strips HTML tags first if present."""
    text = _strip_html_tags(content) if _is_rich_html(content) else content
    return HASHTAG_PATTERN.findall(text)


def parse_mentions(content: str) -> List[str]:
    """Extract @mentions from content. Strips HTML tags first if present."""
    text = _strip_html_tags(content) if _is_rich_html(content) else content
    return MENTION_PATTERN.findall(text)


def parse_emoji_names(content: str) -> List[str]:
    """Extract custom emoji shortcode names (without colons) from content.

    Strips HTML tags first if present so ``:name:`` inside rich text is
    detected. Returns a de-duplicated, order-preserving list.

    Only standalone shortcodes count (see :data:`EMOJI_PATTERN`): a colon that
    is glued to a word character on the outside, as in ``14:50:47`` or
    ``abc:def:ghi``, is not a shortcode boundary, so nothing is extracted
    from a timestamp or a ``key:value:more`` run.
    """
    text = _strip_html_tags(content) if _is_rich_html(content) else content
    seen = []
    for name in EMOJI_PATTERN.findall(text):
        if name not in seen:
            seen.append(name)
    return seen


def render_emoji_html(
    name: str,
    url: Optional[str],
    unicode_char: Optional[str],
    emoji_id: Optional[int] = None,
) -> str:
    """Render a single custom emoji to an HTML snippet.

    Image-backed emojis become an ``<img class="custom-emoji">`` and
    unicode emojis become a ``<span class="custom-emoji">``. The original
    ``:name:`` shortcode is preserved in the title/alt for accessibility.

    When ``emoji_id`` is given the image is served through the stable
    ``/social/emojis/{id}/image`` endpoint rather than its raw storage URL,
    so image emojis keep working even if the underlying storage URL changes.
    Unicode (standard) emojis just emit the glyph for native rendering.
    """
    shortcode = f":{name}:"
    if url:
        if emoji_id is not None:
            src = f"/social/emojis/{int(emoji_id)}/image"
        else:
            src = url
        safe_url = html.escape(src, quote=True)
        return (
            f'<img class="custom-emoji" src="{safe_url}" '
            f'alt="{html.escape(shortcode)}" title="{html.escape(shortcode)}" '
            f'draggable="false">'
        )
    if unicode_char:
        return (
            f'<span class="emoji" title="{html.escape(shortcode)}">'
            f"{html.escape(unicode_char)}</span>"
        )
    return html.escape(shortcode)


def _apply_emojis(escaped: str, emoji_mapping: Optional[Dict[str, str]]) -> str:
    """Replace ``:name:`` shortcodes with rendered emoji HTML.

    ``emoji_mapping`` maps an emoji name (without colons) to a pre-rendered
    HTML snippet. Unknown shortcodes are left untouched so ordinary uses of
    colons (e.g. ``:)`` or ``ratio 16:9 here``) are not mangled.

    ``escaped`` is already HTML-escaped text. :data:`EMOJI_PATTERN` only
    matches shortcodes whose colons are not glued to a word character on the
    outside, so ``14:50:47`` keeps its ``:50:`` even when an emoji named
    ``50`` exists, while ``:50:`` on its own, ``:a::b:`` and
    ``&quot;:smile:&quot;`` (the ``;`` and ``&`` of an entity are not word
    characters) all render.
    """
    if not emoji_mapping:
        return escaped

    def _replace(match: "re.Match") -> str:
        name = match.group(1)
        rendered = emoji_mapping.get(name)
        return rendered if rendered is not None else match.group(0)

    return EMOJI_PATTERN.sub(_replace, escaped)


def _process_text_node(
    text: str,
    url_mapping: Optional[Dict[str, str]] = None,
    emoji_mapping: Optional[Dict[str, str]] = None,
) -> str:
    """
    Process a single text node: convert mentions, hashtags, and URLs to links.
    The text is HTML-escaped first, then patterns are applied.
    """
    escaped = html.escape(text)

    # Convert mentions to links
    escaped = MENTION_PATTERN.sub(
        r'<a href="/user/\1" class="mention">@\1</a>', escaped
    )

    # Convert hashtags to links
    escaped = HASHTAG_PATTERN.sub(r'<a href="/tag/\1" class="hashtag">#\1</a>', escaped)

    # URL detection and linking
    from txwtf.core.links import URL_PATTERN

    def url_replacer(match):
        matched = match.group(0)
        # URL_PATTERN runs against html-escaped text, so e.g. ``&`` in
        # query strings appears here as ``&amp;``. url_mapping keys are
        # the raw URLs stored on ShortenedUrl, so unescape before lookup.
        raw_url = html.unescape(matched)
        href_url = url_mapping.get(raw_url, matched) if url_mapping else matched
        return f'<a href="{href_url}" target="_blank" rel="noopener noreferrer" class="post-link" data-original-url="{matched}">{matched}</a>'

    escaped = URL_PATTERN.sub(url_replacer, escaped)

    # Replace :emoji: shortcodes last so they don't interfere with the
    # mention/hashtag/URL substitutions above.
    escaped = _apply_emojis(escaped, emoji_mapping)

    return escaped


def render_content_html(
    content: str,
    url_mapping: Optional[Dict[str, str]] = None,
    emoji_mapping: Optional[Dict[str, str]] = None,
) -> str:
    """
    Render post content to HTML.

    Handles both plain text content (legacy) and rich HTML content (from Quill editor).

    For plain text:
    - Escapes HTML entities
    - Converts @mentions to links
    - Converts #hashtags to links
    - Converts URLs to links (with optional shortlink mapping)
    - Preserves newlines

    For rich HTML (Quill):
    - Sanitizes HTML (strips dangerous tags/attributes)
    - Walks text nodes to add mention/hashtag/URL links
    - Preserves the rich text formatting

    Args:
        content: The post content (plain text or Quill HTML)
        url_mapping: Optional dict mapping original URLs to short URLs.
    """
    if not content:
        return ""

    # Detect if content is rich HTML from Quill editor
    if _is_rich_html(content):
        # Sanitize the HTML
        sanitized = sanitize_html(content)

        # Parse and walk text nodes to add hashtag/mention/URL links
        soup = BeautifulSoup(sanitized, "html.parser")

        for text_node in list(soup.find_all(string=True)):
            # Skip text inside <a> tags (already a link), <pre>, and <code>
            if text_node.parent and text_node.parent.name in ("a", "pre", "code"):
                continue

            original = str(text_node)
            if not original.strip():
                continue

            processed = _process_text_node(original, url_mapping, emoji_mapping)

            # Only replace if something changed
            if processed != html.escape(original):
                new_content = BeautifulSoup(processed, "html.parser")
                text_node.replace_with(new_content)

        return str(soup)

    # Legacy plain text path
    escaped = html.escape(content)

    # Convert mentions to links
    escaped = MENTION_PATTERN.sub(
        r'<a href="/user/\1" class="mention">@\1</a>', escaped
    )

    # Convert hashtags to links
    escaped = HASHTAG_PATTERN.sub(r'<a href="/tag/\1" class="hashtag">#\1</a>', escaped)

    # URL detection and linking - use the same pattern as links.py for consistency
    from txwtf.core.links import URL_PATTERN

    def url_replacer(match):
        matched = match.group(0)
        # URL_PATTERN runs against html-escaped text, so e.g. ``&`` in
        # query strings appears here as ``&amp;``. url_mapping keys are
        # the raw URLs stored on ShortenedUrl, so unescape before lookup.
        raw_url = html.unescape(matched)
        href_url = url_mapping.get(raw_url, matched) if url_mapping else matched
        return f'<a href="{href_url}" target="_blank" rel="noopener noreferrer" class="post-link" data-original-url="{matched}">{matched}</a>'

    escaped = URL_PATTERN.sub(url_replacer, escaped)

    # Preserve newlines
    escaped = escaped.replace("\n", "<br>")

    # Replace :emoji: shortcodes last.
    escaped = _apply_emojis(escaped, emoji_mapping)

    return escaped


def slugify_tag(tag_name: str) -> str:
    """Convert tag name to URL-safe slug."""
    # Lowercase and replace non-alphanumeric with hyphens
    slug = re.sub(r"[^\w]", "-", tag_name.lower())
    # Remove consecutive hyphens
    slug = re.sub(r"-+", "-", slug)
    # Remove leading/trailing hyphens
    return slug.strip("-")


# =============================================================================
# Post Operations
# =============================================================================


async def _federate_local_activity(
    session: AsyncSession,
    *,
    obj_type: str,
    actor_user_id: int,
    payload: dict,
    ref: Optional[str] = None,
    object_uuid: Optional[str] = None,
) -> None:
    """Best-effort: enqueue a locally-originated activity for federated push.

    Guarded so that a federation-disabled deployment (or any signing/enqueue
    error) never affects the local action. Delivery is durable via the
    ``federation_outbox`` queue drained by the leader-elected outbox worker.
    """
    try:
        from txwtf.core import federation as _fed
        from txwtf.core import fed_outbound

        if not await _fed.is_federation_enabled(session):
            return
        local_domain = await _fed.get_local_domain(session)
        author = await session.get(User, actor_user_id)
        actor = (
            f"{author.username}@{local_domain}"
            if author is not None
            else f"unknown@{local_domain}"
        )
        await fed_outbound.enqueue_activity(
            session,
            activity="Create",
            obj_type=obj_type,
            actor=actor,
            payload=payload,
            ref=ref,
            object_uuid=object_uuid,
        )
    except Exception as exc:  # noqa: BLE001 - federation must never break local ops
        logger.warning(f"Federation enqueue failed ({obj_type}): {exc}")


def _post_federates(post: Post) -> bool:
    """Whether a post is pushed to peers: public, not paid, not ephemeral and
    not a repost (docs/FEDERATION.md#subscriptions-and-the-federated-timeline)."""
    return (
        post.visibility == PostVisibility.PUBLIC
        and not post.is_paid_content
        and not post.is_ephemeral
        and post.repost_id is None
    )


async def _group_may_receive(
    session: AsyncSession,
    shared_group_id: int,
    author_id: int,
    group_id: Optional[int],
    conversation_id: Optional[int],
) -> bool:
    """Whether a file shared with ``shared_group_id`` may be attached by
    ``author_id`` to a post for ``group_id`` or a message in
    ``conversation_id``: the author is a member, and the post or conversation
    stays inside the group."""
    members = select(GroupAssociation.user_id).where(
        GroupAssociation.group_id == shared_group_id
    )
    is_member = (
        await session.exec(members.where(GroupAssociation.user_id == author_id))
    ).first()
    if is_member is None:
        return False
    if group_id is not None:
        return group_id == shared_group_id
    if conversation_id is not None:
        outsider = (
            await session.exec(
                select(ConversationParticipant.user_id).where(
                    ConversationParticipant.conversation_id == conversation_id,
                    ConversationParticipant.left_at == None,  # noqa: E711
                    col(ConversationParticipant.user_id).not_in(members),
                )
            )
        ).first()
        return outsider is None
    return False


async def _check_attachment_ids(
    session: AsyncSession,
    file_ids: Optional[List[int]],
    author_id: int,
    group_id: Optional[int] = None,
    conversation_id: Optional[int] = None,
) -> List[int]:
    """Check that ``author_id`` may attach each file, and return the ids in
    order without duplicates.

    A post or message hands its viewers a URL for every attachment, signed
    when the file is private, so attaching a file shares it. A file that is
    not deleted may be attached when:

    - ``author_id`` owns it;
    - it is not private and is global (a site asset every user can read); or
    - it is not private, is shared with a group the author belongs to, and
      the post or conversation stays inside that group: a GROUP post for that
      group (``group_id``), or a conversation (``conversation_id``) whose
      current participants are all members.

    Private files are owner-only, as for reads (``_viewer_can_read_file`` in
    txwtf.api.social). Another user's non-private file is refused too: it is
    not public, only unlisted. A missing id gets the same error as a refused
    one, so ids can't be probed.
    """
    if not file_ids:
        return []
    ids = list(dict.fromkeys(file_ids))
    rows = await session.exec(
        select(UserFile).where(
            col(UserFile.id).in_(ids),
            UserFile.deleted == False,  # noqa: E712
        )
    )
    files = {f.id: f for f in rows.all()}
    group_ok: Dict[int, bool] = {}
    for file_id in ids:
        f = files.get(file_id)
        allowed = f is not None and f.user_id == author_id
        if f is not None and not allowed and not f.is_private:
            if f.is_global:
                allowed = True
            elif f.shared_with_group_id is not None:
                gid = f.shared_with_group_id
                if gid not in group_ok:
                    group_ok[gid] = await _group_may_receive(
                        session, gid, author_id, group_id, conversation_id
                    )
                allowed = group_ok[gid]
        if not allowed:
            raise SocialError(
                ErrorCode.InvalidInput,
                f"Cannot attach file {file_id}: it does not exist or you "
                "may not share it here",
            )
    return ids


async def create_post(
    session: AsyncSession,
    user_id: int,
    content: str,
    visibility: PostVisibility = PostVisibility.PUBLIC,
    reply_to_id: Optional[int] = None,
    repost_id: Optional[int] = None,
    visible_to_group_id: Optional[int] = None,
    attachment_ids: Optional[List[int]] = None,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
    is_paid_content: bool = False,
    price_scrip: Optional[Decimal] = None,
    expires_in: Optional[int] = None,
) -> Post:
    """
    Create a new post.

    - Parses content for #hashtags and @mentions
    - Renders markdown to HTML
    - Creates hashtag and mention associations
    - Updates parent post counts
    - Emits events for real-time updates

    Args:
        session: Database session
        user_id: ID of the user creating the post
        content: Raw post content (markdown)
        visibility: Post visibility setting
        reply_to_id: ID of post being replied to (optional)
        repost_id: ID of post being reposted (optional)
        visible_to_group_id: Group ID for GROUP visibility
        attachment_ids: List of UserFile IDs to attach
        emit_event: Whether to emit real-time event
        acting_user_id: User performing the action (for permission check)

    Returns:
        The created Post object
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check: creating post for self vs. for another user
    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialPostCreateAsUser)
    else:
        await authorize_database_session(session, PermissionCode.SocialPostCreate)

    # Validate content - allow empty content only if attachments or repost
    content = content or ""
    has_attachments = attachment_ids and len(attachment_ids) > 0
    if not content.strip() and not has_attachments and not repost_id:
        raise SocialError(
            ErrorCode.InvalidInput,
            "Post must have content, attachments, or be a repost",
        )

    if len(content) > 4096:
        raise SocialError(
            ErrorCode.InvalidInput, "Post content too long (max 4096 chars)"
        )

    # Validate paid-content pricing
    if is_paid_content:
        try:
            price_scrip = Decimal(str(price_scrip))
        except Exception:
            raise PostUnlockInvalidPriceError(price_scrip)
        if price_scrip <= 0:
            raise PostUnlockInvalidPriceError(price_scrip)
    else:
        price_scrip = None

    # Validate disappearing-post expiration
    expires_at = None
    is_ephemeral = False
    if expires_in is not None:
        try:
            expires_in = int(expires_in)
        except (TypeError, ValueError):
            raise SocialError(ErrorCode.InvalidInput, "Invalid expiration duration")
        if expires_in <= 0:
            raise SocialError(
                ErrorCode.InvalidInput, "Expiration duration must be positive"
            )
        # Paid-disappearing posts must give viewers a reasonable window to
        # unlock before the content vanishes (Feature 4).
        if is_paid_content and expires_in < 300:
            raise SocialError(
                ErrorCode.InvalidInput,
                "Paid disappearing posts must last at least 300 seconds",
            )
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        is_ephemeral = True

    # Resolve the reply / repost targets with the author's own visibility. A
    # target the author is not allowed to see must behave exactly like a
    # missing post (PostNotFoundError -> 404, the same as a direct GET), so a
    # guessed id cannot be used as an existence oracle, to inflate the
    # target's reply/repost counters, or to push a "replied" notification to
    # its author.
    thread_root_id = None
    parent_post = None
    if reply_to_id:
        parent_post = await _get_post_visible_to(session, reply_to_id, user_id)
        thread_root_id = parent_post.thread_root_id or parent_post.id
    if repost_id:
        await _get_post_visible_to(session, repost_id, user_id)

    attachment_ids = await _check_attachment_ids(
        session,
        attachment_ids,
        user_id,
        group_id=(visible_to_group_id if visibility == PostVisibility.GROUP else None),
    )

    # Render content to HTML
    emoji_mapping = await build_emoji_mapping(session, content)
    content_html = render_content_html(content, emoji_mapping=emoji_mapping)

    # Create the post
    post = Post(
        user_id=user_id,
        content=content,
        content_html=content_html,
        visibility=visibility,
        reply_to_id=reply_to_id,
        repost_id=repost_id,
        thread_root_id=thread_root_id,
        visible_to_group_id=visible_to_group_id,
        is_paid_content=is_paid_content,
        price_scrip=price_scrip,
        expires_at=expires_at,
        is_ephemeral=is_ephemeral,
    )

    session.add(post)
    try:
        await session.flush()  # Get the post ID
    except DBAPIError as exc:
        if "StringDataRightTruncation" in str(type(exc.orig).__name__):
            raise SocialError(
                ErrorCode.InvalidInput,
                "Post content too long after rendering",
            )
        raise

    # Parse and create hashtags
    hashtag_names = parse_hashtags(content)
    await _process_hashtags(session, post.id, user_id, hashtag_names)

    # Parse and create mentions
    mention_usernames = parse_mentions(content)
    mentioned_users = await _process_mentions(session, post.id, mention_usernames)

    # Add attachments
    if attachment_ids:
        for order, file_id in enumerate(attachment_ids):
            attachment = PostAttachment(
                post_id=post.id,
                user_file_id=file_id,
                display_order=order,
            )
            session.add(attachment)

    # Update parent post counts
    if reply_to_id:
        await _increment_post_count(session, reply_to_id, "reply_count")
    if repost_id:
        await _increment_post_count(session, repost_id, "repost_count")

    # Update user's post count
    await _increment_user_count(session, user_id, "post_count")

    # Create notifications for mentions and replies
    create_notification = _get_create_notification()

    # Get the post author's username for notification messages
    author_result = await session.exec(select(User).where(User.id == user_id))
    author = author_result.first()
    author_username = author.username if author else "Someone"

    # Notify mentioned users (but not the post author)
    for mentioned_user in mentioned_users:
        if mentioned_user.id != user_id:  # Don't notify yourself
            await create_notification(
                session=session,
                user_id=mentioned_user.id,
                notification_type=NotificationType.POST_MENTIONED,
                message=f"@{author_username} mentioned you in a post",
                related_id=post.id,
                related_type="post",
                extra_data={
                    "post_id": post.id,
                    "author_id": user_id,
                    "author_username": author_username,
                },
            )

    # Notify the parent post author when someone replies (but not yourself)
    if parent_post is not None and parent_post.user_id != user_id:
        await create_notification(
            session=session,
            user_id=parent_post.user_id,
            notification_type=NotificationType.POST_REPLIED,
            message=f"@{author_username} replied to your post",
            related_id=post.id,
            related_type="post",
            extra_data={
                "post_id": post.id,
                "parent_post_id": reply_to_id,
                "author_id": user_id,
                "author_username": author_username,
            },
        )

    await session.commit()
    await session.refresh(post)

    logger.info(f"Created post {post.id} by user {user_id}")

    # Emit events
    if emit_event:
        await _emit_post_created_event(session, post, mentioned_users)

    # Federate public, non-paid, non-ephemeral posts to subscribed peers. The
    # Object-ID is derived from the post so an edit or delete can name it.
    if _post_federates(post):
        from txwtf.core import fed_feed

        await _federate_local_activity(
            session,
            obj_type="reply" if reply_to_id else "post",
            actor_user_id=user_id,
            payload=fed_feed.post_payload(post),
            object_uuid=fed_feed.post_object_uuid(post),
        )

    return post


async def get_post(
    session: AsyncSession,
    post_id: int,
    viewer_user_id: Optional[int] = None,
    record_view: bool = False,
    bypass_visibility: bool = False,
) -> Optional[Post]:
    """
    Get a post by ID, checking visibility permissions.

    Args:
        session: Database session
        post_id: ID of the post
        viewer_user_id: ID of the user viewing (for permission check)
        record_view: Whether to record this as a view
        bypass_visibility: Admin bypass for visibility check

    Returns:
        Post object if found and accessible, None otherwise
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if bypass_visibility:
        await authorize_database_session(session, PermissionCode.SocialPostRead)
    else:
        await authorize_database_session(session, PermissionCode.SocialPostReadAsUser)

    post = await get_post_internal(session, post_id)

    if post is None:
        return None

    # Check visibility (skip if bypassing)
    if not bypass_visibility and not await _can_view_post(
        session, post, viewer_user_id
    ):
        return None

    # Record view if requested
    if record_view and viewer_user_id:
        await record_post_view(session, post_id, viewer_user_id)
        # Re-fetch post after commit to get fresh state
        post = await get_post_internal(session, post_id)

    return post


async def get_post_internal(
    session: AsyncSession,
    post_id: int,
) -> Optional[Post]:
    """Get post without permission check."""
    statement = select(Post).where(
        Post.id == post_id,
        Post.deleted == False,
    )
    result = await session.exec(statement)
    return result.first()


async def _get_post_visible_to(
    session: AsyncSession,
    post_id: int,
    viewer_user_id: int,
) -> Post:
    """
    Resolve a post that another post is about to point at (a reply or repost
    target) as seen by ``viewer_user_id``.

    Raises ``PostNotFoundError`` both when the post does not exist and when the
    viewer is not allowed to see it, so the two cases are indistinguishable to
    the caller. Unlike ``get_post`` this performs no extra permission check and
    never records a view.
    """
    post = await get_post_internal(session, post_id)
    if post is None or not await _can_view_post(session, post, viewer_user_id):
        raise PostNotFoundError(post_id)
    return post


def _record_post_gone(
    session: AsyncSession,
    post_id: int,
    author_id: int,
    is_public: bool,
    reason: "PostGoneReason",
    deleted_at: datetime,
) -> None:
    """
    Persist a small tombstone in the system log recording WHY a post is gone.

    This lets ``get_post_gone_info`` later distinguish a deleted/expired post
    (HTTP 410 Gone, with a friendly reason) from an ID that never existed
    (HTTP 404). The row is added to the session but NOT committed here — it is
    flushed with the surrounding delete/expire transaction.
    """
    event_code = (
        SystemLogEventCode.SocialPostExpired
        if reason == PostGoneReason.EXPIRED
        else SystemLogEventCode.SocialPostDeleted
    )
    payload = {
        "post_id": post_id,
        "author_id": author_id,
        "was_public": bool(is_public),
        "reason": reason.value,
        "deleted_at": deleted_at.isoformat() if deleted_at else None,
    }
    session.add(
        SystemLog(
            event_code=int(event_code),
            event_time=deleted_at,
            event_desc=json.dumps(payload),
            user_id=author_id,
        )
    )


async def resolve_gone_notifications(
    session: AsyncSession,
    notifications: List[Notification],
) -> Dict[int, str]:
    """
    Identify which notifications point at a now-gone post or conversation.

    Mention/reply/tip/unlock notifications reference a post via
    ``related_type == "post"`` / ``related_id == post_id``; DM notifications
    reference a conversation via ``related_type == "conversation"``. Rather than
    hard-deleting these when the target disappears, we resolve their staleness
    lazily at read time against the dedicated tombstone records written at
    delete/expire time (``SocialPostDeleted`` / ``SocialPostExpired`` for posts,
    ``SocialDMDeleted`` for whole-conversation deletion). This lets the inbox
    show the notification as stale and route a click to the friendly
    "gone" page instead of silently dropping history (POST_TYPES feature 5).

    Returns a mapping of ``notification.id`` → gone-reason string for the subset
    of ``notifications`` whose target is gone. A single per-message DM
    expiry does NOT mark a conversation notification stale (the conversation
    still exists); only a full conversation deletion does.
    """
    post_ids: Set[int] = set()
    convo_ids: Set[int] = set()
    for n in notifications:
        if n.related_id is None:
            continue
        if n.related_type == "post":
            post_ids.add(n.related_id)
        elif n.related_type == "conversation":
            convo_ids.add(n.related_id)

    if not post_ids and not convo_ids:
        return {}

    post_codes = (
        int(SystemLogEventCode.SocialPostDeleted),
        int(SystemLogEventCode.SocialPostExpired),
    )
    dm_deleted_code = int(SystemLogEventCode.SocialDMDeleted)

    rows = (
        await session.exec(
            select(SystemLog).where(
                col(SystemLog.event_code).in_([*post_codes, dm_deleted_code])
            )
        )
    ).all()

    gone_posts: Dict[int, str] = {}
    gone_convos: Dict[int, str] = {}
    for row in rows:
        try:
            data = json.loads(row.event_desc or "{}")
        except (ValueError, TypeError):
            continue
        if row.event_code in post_codes:
            pid = data.get("post_id")
            if pid in post_ids and pid not in gone_posts:
                default = (
                    PostGoneReason.EXPIRED.value
                    if row.event_code == int(SystemLogEventCode.SocialPostExpired)
                    else PostGoneReason.DELETED_BY_AUTHOR.value
                )
                gone_posts[pid] = data.get("reason", default)
        elif row.event_code == dm_deleted_code:
            cid = data.get("conversation_id")
            if cid in convo_ids:
                gone_convos[cid] = "conversation_deleted"

    result: Dict[int, str] = {}
    for n in notifications:
        if n.related_id is None:
            continue
        if n.related_type == "post" and n.related_id in gone_posts:
            result[n.id] = gone_posts[n.related_id]
        elif n.related_type == "conversation" and n.related_id in gone_convos:
            result[n.id] = gone_convos[n.related_id]
    return result


async def get_post_gone_info(
    session: AsyncSession,
    post_id: int,
) -> Dict[str, Any]:
    """
    Determine why a post is unavailable for display to a visitor.

    Returns a dict with ``reason`` (a ``PostGoneReason`` value) and, when the
    post existed and was public, ``deleted_at`` and ``author_username``.

    - A live (non-deleted) post that is merely visibility-restricted reports
      ``not_found`` so its existence is not leaked.
    - A soft-deleted post reports ``deleted_by_author`` / ``deleted_by_admin``.
    - A hard-deleted (expired) post reports ``expired`` via the system-log
      tombstone written at deletion time.
    - An ID that never existed reports ``not_found``.
    """
    info: Dict[str, Any] = {
        "reason": PostGoneReason.NOT_FOUND.value,
        "deleted_at": None,
        "author_username": None,
    }

    # Is there still a row (deleted or not)?
    row = (await session.exec(select(Post).where(Post.id == post_id))).first()

    async def _username(author_id: Optional[int]) -> Optional[str]:
        if not author_id:
            return None
        u = (await session.exec(select(User).where(User.id == author_id))).first()
        return u.username if u else None

    if row is not None:
        if not row.deleted:
            # Live but not visible to this viewer — do not leak existence.
            return info
        # Soft-deleted: prefer the recorded reason, else default to author.
        log = (
            await session.exec(
                select(SystemLog)
                .where(
                    SystemLog.event_code == int(SystemLogEventCode.SocialPostDeleted)
                )
                .order_by(SystemLog.event_time.desc())
            )
        ).all()
        reason = PostGoneReason.DELETED_BY_AUTHOR.value
        was_public = row.visibility == PostVisibility.PUBLIC
        for entry in log:
            try:
                data = json.loads(entry.event_desc or "{}")
            except (ValueError, TypeError):
                continue
            if data.get("post_id") == post_id:
                reason = data.get("reason", reason)
                was_public = bool(data.get("was_public", was_public))
                break
        info["reason"] = reason
        info["deleted_at"] = row.deleted_at.isoformat() if row.deleted_at else None
        if was_public:
            info["author_username"] = await _username(row.user_id)
        return info

    # No row at all — consult the tombstone log (expired or hard-deleted).
    log = (
        await session.exec(
            select(SystemLog)
            .where(
                col(SystemLog.event_code).in_(
                    [
                        int(SystemLogEventCode.SocialPostExpired),
                        int(SystemLogEventCode.SocialPostDeleted),
                    ]
                )
            )
            .order_by(SystemLog.event_time.desc())
        )
    ).all()
    for entry in log:
        try:
            data = json.loads(entry.event_desc or "{}")
        except (ValueError, TypeError):
            continue
        if data.get("post_id") == post_id:
            info["reason"] = data.get("reason", PostGoneReason.EXPIRED.value)
            info["deleted_at"] = data.get("deleted_at")
            if data.get("was_public"):
                info["author_username"] = await _username(data.get("author_id"))
            return info

    return info


async def update_post(
    session: AsyncSession,
    post_id: int,
    user_id: int,
    content: Optional[str] = None,
    emit_event: bool = True,
    is_admin: bool = False,
    url_mapping: Optional[Dict[str, str]] = None,
    show_tip_total: Optional[bool] = None,
    show_revenue_total: Optional[bool] = None,
) -> Post:
    """
    Update a post's content and/or its tip/revenue visibility toggles.

    Only the post author can update (or admin). When ``content`` is provided it
    re-parses hashtags and mentions. ``show_tip_total`` / ``show_revenue_total``
    are applied when not ``None`` so an author can toggle revenue visibility
    after posting without re-editing the body (POST_TYPES feature 1/2).

    Args:
        url_mapping: Optional dict mapping original URLs to short URLs.
                     If provided, links in content_html will use short URLs.
    """
    authorize_database_session = _get_authorize_database_session()

    post = await get_post_internal(session, post_id)

    if post is None:
        raise PostNotFoundError(post_id)

    # Permission check
    if post.user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialPostUpdateAsUser)
    elif is_admin:
        await authorize_database_session(session, PermissionCode.SocialPostUpdate)
    else:
        raise PostAccessDeniedError(post_id)

    # Update content (only when a new body was supplied).
    if content is not None:
        post.content = content
        emoji_mapping = await build_emoji_mapping(session, content)
        post.content_html = render_content_html(
            content, url_mapping, emoji_mapping=emoji_mapping
        )

        # Clear old hashtag associations and create new ones
        await _clear_post_tags(session, post_id)
        hashtag_names = parse_hashtags(content)
        await _process_hashtags(session, post_id, user_id, hashtag_names)

        # Clear old mention associations and create new ones
        await _clear_post_mentions(session, post_id)
        mention_usernames = parse_mentions(content)
        await _process_mentions(session, post_id, mention_usernames)

    # Tip / revenue visibility toggles (independent of a content edit).
    if show_tip_total is not None:
        post.show_tip_total = bool(show_tip_total)
    if show_revenue_total is not None:
        post.show_revenue_total = bool(show_revenue_total)

    await session.commit()
    await session.refresh(post)

    logger.info(f"Updated post {post_id}")

    if emit_event:
        await _emit_post_updated_event(post)

    if content is not None and _post_federates(post):
        from txwtf.core import fed_feed

        await fed_feed.federate_post_update(session, post)

    return post


async def delete_post(
    session: AsyncSession,
    post_id: int,
    user_id: int,
    is_admin: bool = False,
    emit_event: bool = True,
) -> bool:
    """
    Soft delete a post.

    Only the post author or admin can delete.
    """
    authorize_database_session = _get_authorize_database_session()

    post = await get_post_internal(session, post_id)

    if post is None:
        raise PostNotFoundError(post_id)

    # Permission check
    if post.user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialPostDeleteAsUser)
    elif is_admin:
        await authorize_database_session(session, PermissionCode.SocialPostDelete)
    else:
        raise PostAccessDeniedError(post_id)

    # Soft delete
    post.deleted = True
    post.deleted_at = datetime.now(timezone.utc)

    # Record WHY the post is gone so a later visitor can be shown a useful
    # "post deleted" page instead of a generic 404 (POST_TYPES feature 5).
    by_author = post.user_id == user_id
    _record_post_gone(
        session,
        post_id=post.id,
        author_id=post.user_id,
        is_public=post.visibility == PostVisibility.PUBLIC,
        reason=(
            PostGoneReason.DELETED_BY_AUTHOR
            if by_author
            else PostGoneReason.DELETED_BY_ADMIN
        ),
        deleted_at=post.deleted_at,
    )

    # Notifications pointing at this now-gone post are not deleted: they are
    # resolved as stale at read time against the tombstone written above
    # (see resolve_gone_notifications), so the inbox can show them as no longer
    # available and route a click to the friendly gone page.

    # Update parent post counts
    if post.reply_to_id:
        await _decrement_post_count(session, post.reply_to_id, "reply_count")
    if post.repost_id:
        await _decrement_post_count(session, post.repost_id, "repost_count")

    await session.commit()

    logger.info(f"Deleted post {post_id}")

    if emit_event:
        await _emit_post_deleted_event(post)

    if _post_federates(post):
        from txwtf.core import fed_feed

        await fed_feed.federate_post_delete(session, post)

    return True


async def remove_post_expiration(
    session: AsyncSession,
    post_id: int,
    user_id: int,
    is_admin: bool = False,
) -> Post:
    """
    Remove the expiration timer from a disappearing post (make it permanent).

    Only the post author or an admin can do this, and only before the post
    has actually expired.
    """
    authorize_database_session = _get_authorize_database_session()

    post = await get_post_internal(session, post_id)
    if post is None:
        raise PostNotFoundError(post_id)

    if post.user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialPostUpdateAsUser)
    elif is_admin:
        await authorize_database_session(session, PermissionCode.SocialPostUpdate)
    else:
        raise PostAccessDeniedError(post_id)

    post.expires_at = None
    post.is_ephemeral = False
    await session.commit()
    await session.refresh(post)

    logger.info(f"Removed expiration from post {post_id}")
    return post


async def _hard_delete_posts(session: AsyncSession, post_ids: List[int]) -> None:
    """
    Hard-delete a set of posts and all their associated rows, including the
    backing storage files for any attachments.

    This is destructive and irreversible — used by the disappearing-post
    expiration job. Caller is responsible for committing.
    """
    if not post_ids:
        return

    # Collect attachment file storage keys so we can remove the actual files
    # after the DB rows are gone. Only the author's own files go: a shared
    # (global or group) file, or one attached before ownership was checked,
    # belongs to someone else and stays.
    att_rows = (
        await session.exec(
            select(PostAttachment, UserFile)
            .join(UserFile, PostAttachment.user_file_id == UserFile.id)
            .join(Post, Post.id == PostAttachment.post_id)
            .where(
                col(PostAttachment.post_id).in_(post_ids),
                UserFile.user_id == Post.user_id,
            )
        )
    ).all()
    user_file_ids = [uf.id for _, uf in att_rows]
    storage_keys = [uf.storage_key for _, uf in att_rows if uf.storage_key]

    # Delete association / child rows first (respect FKs).
    await session.exec(delete(Reaction).where(col(Reaction.post_id).in_(post_ids)))
    await session.exec(delete(PostTip).where(col(PostTip.post_id).in_(post_ids)))
    await session.exec(delete(PostUnlock).where(col(PostUnlock.post_id).in_(post_ids)))
    await session.exec(delete(Mention).where(col(Mention.post_id).in_(post_ids)))
    await session.exec(delete(PostTag).where(col(PostTag.post_id).in_(post_ids)))
    await session.exec(delete(PostView).where(col(PostView.post_id).in_(post_ids)))
    await session.exec(
        delete(PostAttachment).where(col(PostAttachment.post_id).in_(post_ids))
    )

    # Delete the now-orphaned UserFile rows.
    if user_file_ids:
        await session.exec(delete(UserFile).where(col(UserFile.id).in_(user_file_ids)))

    # Break self-referential FKs (reply_to_id, repost_id, thread_root_id all
    # point at post.id) before the final DELETE. MySQL enforces FKs row-by-row
    # inside a single DELETE, so a parent post can be removed before its child
    # and trigger "Cannot delete or update a parent row" even though every
    # referrer is also in the delete set. Nulling the self-references first
    # makes the ordering irrelevant.
    from sqlalchemy import update

    await session.exec(
        update(Post)
        .where(col(Post.id).in_(post_ids))
        .values(reply_to_id=None, repost_id=None, thread_root_id=None)
    )

    # Finally delete the posts themselves.
    await session.exec(delete(Post).where(col(Post.id).in_(post_ids)))

    # Remove the physical files (best-effort; DB is the source of truth).
    if storage_keys:
        try:
            from txwtf.core.storage import get_storage_backend

            storage = get_storage_backend()
            for key in storage_keys:
                try:
                    await storage.delete(key)
                except Exception as exc:  # pragma: no cover - best effort
                    logger.warning(f"Failed to delete storage key {key}: {exc}")
        except RuntimeError:
            # Storage backend not initialized (e.g. in some test contexts).
            pass


async def expire_post(
    session: AsyncSession,
    post_id: int,
    emit_event: bool = True,
) -> bool:
    """
    Hard-delete an expired disappearing post, its entire reply thread, and all
    associated data (attachments, reactions, tips, unlocks, mentions, tags,
    views). This is irreversible.

    Returns True if the post was found and deleted, False otherwise.
    """
    post = await get_post_internal(session, post_id)
    if post is None:
        return False

    # Gather the post + all replies in its thread.
    thread_root_id = post.thread_root_id or post.id
    reply_rows = (
        await session.exec(
            select(Post.id).where(
                or_(
                    Post.id == thread_root_id,
                    Post.thread_root_id == thread_root_id,
                    Post.reply_to_id == post.id,
                )
            )
        )
    ).all()
    post_ids = sorted(set(list(reply_rows) + [post.id]))

    # Capture author + parent links before deletion for event/count updates.
    author_id = post.user_id
    reply_to_id = post.reply_to_id
    repost_id = post.repost_id

    # Capture (author, visibility) for every post in the thread BEFORE deletion
    # so a later visitor to any of these now-gone posts can be shown an
    # "expired" page instead of a generic 404 (POST_TYPES feature 5).
    gone_rows = (
        await session.exec(
            select(Post.id, Post.user_id, Post.visibility).where(
                col(Post.id).in_(post_ids)
            )
        )
    ).all()
    expired_at = datetime.now(timezone.utc)

    await _hard_delete_posts(session, post_ids)

    for gid, guid, gvis in gone_rows:
        _record_post_gone(
            session,
            post_id=gid,
            author_id=guid,
            is_public=gvis == PostVisibility.PUBLIC,
            reason=PostGoneReason.EXPIRED,
            deleted_at=expired_at,
        )
        # Notifications referencing each now-gone post are resolved as stale
        # at read time via the tombstone above (resolve_gone_notifications);
        # they are intentionally retained rather than hard-deleted.

    # Adjust parent counters if this post was itself a reply/repost that is
    # NOT part of the deleted set (it always is for replies, but a top-level
    # disappearing post may be a reply to a surviving parent).
    if reply_to_id and reply_to_id not in post_ids:
        await _decrement_post_count(session, reply_to_id, "reply_count")
    if repost_id and repost_id not in post_ids:
        await _decrement_post_count(session, repost_id, "repost_count")

    await session.commit()

    logger.info(
        f"Expired (hard-deleted) post {post_id} and {len(post_ids)} thread rows"
    )

    if emit_event:
        await _emit_post_expired_event(post_id, author_id)

    return True


async def get_expired_post_ids(session: AsyncSession, limit: int = 200) -> List[int]:
    """Return IDs of posts whose expiration time has passed."""
    now = datetime.now(timezone.utc)
    rows = (
        await session.exec(
            select(Post.id)
            .where(
                Post.expires_at != None,  # noqa: E711
                Post.expires_at <= now,
                Post.deleted == False,
            )
            .limit(limit)
        )
    ).all()
    return list(rows)


async def get_thread(
    session: AsyncSession,
    post_id: int,
    viewer_user_id: Optional[int] = None,
    limit: int = 100,
) -> List[Post]:
    """
    Get full thread of replies for a post.

    Returns the post and all its replies in chronological order.
    """
    # Get the root post
    post = await get_post(session, post_id, viewer_user_id)
    if post is None:
        return []

    # Determine thread root
    thread_root_id = post.thread_root_id or post.id

    # Get all posts in thread
    statement = (
        select(Post)
        .where(
            or_(
                Post.id == thread_root_id,
                Post.thread_root_id == thread_root_id,
            ),
            Post.deleted == False,
        )
        .order_by(Post.created_at)
        .limit(limit)
    )

    result = await session.exec(statement)
    posts = result.all()

    # Filter by visibility
    visible_posts = []
    for p in posts:
        if await _can_view_post(session, p, viewer_user_id):
            visible_posts.append(p)

    return visible_posts


async def get_direct_replies(
    session: AsyncSession,
    post_id: int,
    viewer_user_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Post]:
    """
    Get direct replies to a post (not the full thread).

    Returns only posts that are direct replies to the specified post,
    ordered by creation time descending.
    """
    # Verify post exists
    post = await get_post(session, post_id, viewer_user_id)
    if post is None:
        return []

    # Get direct replies (posts where reply_to_id = post_id).
    # Replies are ordered oldest-first so threads read top-to-bottom like a
    # conversation; the public feed uses newest-first because it's a stream.
    statement = (
        select(Post)
        .where(
            Post.reply_to_id == post_id,
            Post.deleted == False,
        )
        .order_by(Post.created_at.asc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(statement)
    posts = result.all()

    # Filter by visibility
    visible_posts = []
    for p in posts:
        if await _can_view_post(session, p, viewer_user_id):
            visible_posts.append(p)

    return visible_posts


# =============================================================================
# Reaction Operations
# =============================================================================


async def get_or_create_emoji(
    session: AsyncSession,
    name: str,
    unicode_char: Optional[str] = None,
) -> Emoji:
    """Get or create an emoji by name."""
    statement = select(Emoji).where(Emoji.name == name)
    result = await session.exec(statement)
    emoji = result.first()

    if emoji is None:
        emoji = Emoji(
            name=name,
            shortcode=name,
            unicode=unicode_char,
            enabled=True,
        )
        session.add(emoji)
        await session.flush()

    return emoji


async def add_reaction(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    emoji_name: str = "heart",
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> Reaction:
    """
    Add a reaction to a post.

    Users can react with different emojis.
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialReactionCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialReactionCreate)

    # The dislike signal is managed through dislike_post(), not the generic
    # reaction path, so its reserved emoji can't be applied as a normal like.
    if emoji_name == RESERVED_DISLIKE_EMOJI:
        raise SocialError(ErrorCode.InvalidInput, "Invalid reaction")

    # Verify post exists and is accessible
    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    # Get or create emoji
    emoji = await get_or_create_emoji(session, emoji_name)

    # Check if reaction already exists
    statement = select(Reaction).where(
        Reaction.user_id == user_id,
        Reaction.post_id == post_id,
        Reaction.emoji_id == emoji.id,
    )
    result = await session.exec(statement)
    existing = result.first()

    if existing is not None and not existing.deleted:
        return existing  # Already reacted

    # Likes and dislikes are mutually exclusive: reacting clears an active
    # dislike from the same user (POST_TYPES feature 7).
    await _clear_dislike(session, user_id, post_id)

    if existing is not None:
        # Revive a previously soft-deleted reaction rather than inserting a new
        # row, which would collide with the (user_id, post_id, emoji_id) unique
        # constraint.
        existing.deleted = False
        reaction = existing
    else:
        reaction = Reaction(
            user_id=user_id,
            post_id=post_id,
            emoji_id=emoji.id,
        )
        session.add(reaction)

    # Update post reaction count (engagement signal). Only an explicit like
    # (the heart) feeds like_count, the positive axis of the net-sentiment
    # score — other emoji reactions are engagement-only (POST_TYPES feature 7).
    await _increment_post_count(session, post_id, "reaction_count")
    if emoji_name == LIKE_EMOJI:
        await _increment_post_count(session, post_id, "like_count")

    await session.commit()
    await session.refresh(reaction)

    logger.info(f"User {user_id} reacted to post {post_id} with {emoji_name}")

    if emit_event:
        await _emit_reaction_event(
            session, reaction, post, EventType.POST_REACTION_ADDED
        )

    # Federate reactions on public posts to subscribed peers.
    if post.visibility == PostVisibility.PUBLIC:
        await _federate_local_activity(
            session,
            obj_type="reaction",
            actor_user_id=user_id,
            payload={
                "post_id": post_id,
                "emoji": emoji_name,
            },
        )

    return reaction


async def remove_reaction(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    emoji_name: str = "heart",
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Remove a reaction from a post.
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialReactionDeleteAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialReactionDelete)

    # Get emoji
    statement = select(Emoji).where(Emoji.name == emoji_name)
    result = await session.exec(statement)
    emoji = result.first()

    if emoji is None:
        return False

    # Find the reaction
    statement = select(Reaction).where(
        Reaction.user_id == user_id,
        Reaction.post_id == post_id,
        Reaction.emoji_id == emoji.id,
        Reaction.deleted == False,
    )
    result = await session.exec(statement)
    reaction = result.first()

    if reaction is None:
        return False

    # Soft delete
    reaction.deleted = True

    # Update post reaction count (engagement). Only the heart like feeds the
    # like_count sentiment signal (POST_TYPES feature 7).
    await _decrement_post_count(session, post_id, "reaction_count")
    if emoji_name == LIKE_EMOJI:
        await _decrement_post_count(session, post_id, "like_count")

    await session.commit()

    logger.info(f"User {user_id} removed reaction from post {post_id}")

    if emit_event:
        post = await get_post_internal(session, post_id)
        if post:
            await _emit_reaction_event(
                session, reaction, post, EventType.POST_REACTION_REMOVED
            )

    return True


# ==========================================================================
# Dislike / scoring (POST_TYPES feature 7)
# ==========================================================================


async def ensure_dislike_emoji(session: AsyncSession) -> Emoji:
    """Idempotently create the reserved ``__dislike__`` emoji used to back the
    thumbs-down signal. Safe to call on startup or lazily on first dislike."""
    return await get_or_create_emoji(session, RESERVED_DISLIKE_EMOJI, "\U0001f44e")


async def _clear_dislike(session: AsyncSession, user_id: int, post_id: int) -> bool:
    """Soft-delete a user's active dislike on a post and decrement the post's
    dislike_count. Returns True if a dislike was cleared. Does not commit."""
    dislike_emoji = await ensure_dislike_emoji(session)
    statement = select(Reaction).where(
        Reaction.user_id == user_id,
        Reaction.post_id == post_id,
        Reaction.emoji_id == dislike_emoji.id,
        Reaction.deleted == False,
    )
    result = await session.exec(statement)
    reaction = result.first()
    if reaction is None:
        return False
    reaction.deleted = True
    await _decrement_post_count(session, post_id, "dislike_count")
    return True


async def has_user_disliked(session: AsyncSession, user_id: int, post_id: int) -> bool:
    """Check whether the user currently has an active dislike on a post."""
    if not user_id:
        return False
    dislike_emoji = await ensure_dislike_emoji(session)
    statement = select(Reaction.id).where(
        Reaction.user_id == user_id,
        Reaction.post_id == post_id,
        Reaction.emoji_id == dislike_emoji.id,
        Reaction.deleted == False,
    )
    result = await session.exec(statement)
    return result.first() is not None


async def dislike_post(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Register a thumbs-down on a post. Dislikes are stored as a reserved-emoji
    reaction, counted via Post.dislike_count, and kept out of the public
    reaction summary. Liking and disliking are mutually exclusive — disliking
    clears the user's active like (any reaction) on the post.

    Returns True if a new dislike was created, False if it already existed.

    Raises:
        PostNotFoundError: post does not exist / is not visible
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialReactionCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialReactionCreate)

    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    dislike_emoji = await ensure_dislike_emoji(session)

    # Already disliked?
    statement = select(Reaction).where(
        Reaction.user_id == user_id,
        Reaction.post_id == post_id,
        Reaction.emoji_id == dislike_emoji.id,
    )
    result = await session.exec(statement)
    existing = result.first()
    if existing is not None and not existing.deleted:
        return False

    # Disliking clears the user's active reactions on the post (mutual
    # exclusivity of sentiment). Each cleared reaction decrements the
    # engagement count; only a cleared heart-like also decrements the
    # like_count sentiment signal (POST_TYPES feature 7).
    like_emoji = await get_or_create_emoji(session, LIKE_EMOJI)
    like_statement = select(Reaction).where(
        Reaction.user_id == user_id,
        Reaction.post_id == post_id,
        Reaction.emoji_id != dislike_emoji.id,
        Reaction.deleted == False,
    )
    like_result = await session.exec(like_statement)
    cleared_likes = list(like_result.all())
    for like in cleared_likes:
        like.deleted = True
        await _decrement_post_count(session, post_id, "reaction_count")
        if like.emoji_id == like_emoji.id:
            await _decrement_post_count(session, post_id, "like_count")

    if existing is not None:
        # Revive a previously soft-deleted dislike rather than inserting a new
        # row (avoids the unique-constraint collision).
        existing.deleted = False
    else:
        reaction = Reaction(
            user_id=user_id,
            post_id=post_id,
            emoji_id=dislike_emoji.id,
        )
        session.add(reaction)
    await _increment_post_count(session, post_id, "dislike_count")

    await session.commit()

    logger.info("User %s disliked post %s", user_id, post_id)
    return True


async def undislike_post(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Remove a user's dislike from a post. Returns True if a dislike was removed,
    False if there was none.
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialReactionDeleteAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialReactionDelete)

    cleared = await _clear_dislike(session, user_id, post_id)
    await session.commit()
    if cleared:
        logger.info("User %s removed dislike from post %s", user_id, post_id)
    return cleared


def compute_post_score(post: Post) -> int:
    """Net like/dislike score used for read-level content filtering."""
    return (post.like_count or 0) - (post.dislike_count or 0)


async def get_user_read_level(session: AsyncSession, user_id: Optional[int]) -> int:
    """Return a user's content-filter threshold, or the default for anonymous
    or unknown users."""
    if not user_id:
        return DEFAULT_READ_LEVEL
    result = await session.exec(select(User.read_level).where(User.id == user_id))
    level = result.first()
    return DEFAULT_READ_LEVEL if level is None else int(level)


async def set_user_read_level(
    session: AsyncSession, user_id: int, read_level: int
) -> int:
    """Update a user's content-filter threshold (clamped to a sane range).
    Returns the stored value."""
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.UserWriteSelf)

    clamped = max(MIN_READ_LEVEL, min(MAX_READ_LEVEL, int(read_level)))
    from sqlalchemy import update

    stmt = update(User).where(User.id == user_id).values(read_level=clamped)
    await session.exec(stmt)
    await session.commit()
    return clamped


def _read_level_condition(viewer_user_id: Optional[int], read_level: int):
    """SQLAlchemy predicate for the read-level feed filter: show a post when its
    net score meets the viewer's threshold, OR it is promoted, OR the viewer is
    its author."""
    score_ok = (Post.like_count - Post.dislike_count) >= read_level
    clauses = [Post.is_promoted == True, score_ok]  # noqa: E712
    if viewer_user_id:
        clauses.append(Post.user_id == viewer_user_id)
    return or_(*clauses)


# ---------------------------------------------------------------------------
# Feed ranking algorithm (POST_TYPES feature 8)
# ---------------------------------------------------------------------------

FEED_MODE_RANKED = "ranked"
FEED_MODE_LATEST = "latest"
FEED_MODE_TRENDING = "trending"
VALID_FEED_MODES = {FEED_MODE_RANKED, FEED_MODE_LATEST, FEED_MODE_TRENDING}
DEFAULT_FEED_MODE = FEED_MODE_RANKED

# How many candidate posts to over-fetch (× requested limit) before scoring.
FEED_CANDIDATE_MULTIPLIER = 3
# Window (hours) considered "recent" for the trending feed.
TRENDING_WINDOW_HOURS = 24
# Page positions at which promoted posts are injected into a ranked/trending
# feed, and the maximum promoted posts shown per page.
PROMOTED_INJECT_POSITIONS = (0, 4)
MAX_PROMOTED_PER_PAGE = 2

# Fairness tuning (POST_TYPES feature 8 fairness pass).
# Raw engagement is funnelled through a saturating curve so a single
# high-volume/high-follower account (e.g. a media brand) cannot permanently
# bury fresh posts — recency stays competitive and new posts get a fair shot.
ENGAGEMENT_SATURATION = 50
# How strongly a paid promotion lifts a post's *organic* score. A promotion's
# primary benefit is its guaranteed injected slots (see PROMOTED_INJECT_
# POSITIONS); the organic score multiplier is deliberately gentle so promoted
# posts don't also dominate the entire ranking.
PROMO_SCORE_WEIGHT = 0.25


def normalize_feed_mode(mode: Optional[str]) -> str:
    """Coerce an arbitrary mode string to a valid feed mode (default ranked)."""
    if not mode:
        return DEFAULT_FEED_MODE
    mode = str(mode).strip().lower()
    return mode if mode in VALID_FEED_MODES else DEFAULT_FEED_MODE


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a possibly-naive datetime to an aware UTC datetime."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def post_engagement(post: Post) -> int:
    """Raw interaction count used for engagement scoring and trending.

    reaction_count already includes every reaction (hearts and otherwise), so
    like_count is intentionally NOT added here — hearts are counted once via
    reaction_count. like_count feeds only the net-sentiment term in
    compute_feed_score (POST_TYPES feature 7/8).
    """
    return (
        (post.reaction_count or 0)
        + (post.reply_count or 0)
        + (post.repost_count or 0)
        + (post.tip_count or 0)
    )


def compute_feed_score(post: Post, now: Optional[datetime] = None) -> float:
    """Composite ranking score for a post in the ranked feed (feature 8).

    Combines recency (6h half-life), engagement, net like/dislike score, and a
    tip boost, then multiplies by an active-promotion tier multiplier.
    """
    from txwtf.core.scrip import PROMOTION_TIER_CONFIG

    if now is None:
        now = datetime.now(timezone.utc)
    now = _as_utc(now)

    created = _as_utc(post.created_at) or now
    age_hours = max((now - created).total_seconds() / 3600.0, 0.0)
    recency = 2 ** (-age_hours / 6.0)

    # Saturating engagement term in [0, 1] so virality can't dwarf recency.
    engagement_raw = math.log1p(post_engagement(post))
    engagement = min(engagement_raw / math.log1p(ENGAGEMENT_SATURATION), 1.0)

    # Net like/dislike sentiment clamped to [-1, 1].
    net = (post.like_count or 0) - (post.dislike_count or 0)
    net_score = max(min(net / 10.0, 1.0), -1.0)

    tip_total = float(post.tip_total_scrip or 0)
    tip_boost = min(tip_total / 100.0, 1.0)

    promo_mult = 1.0
    if post.is_promoted:
        promoted_until = _as_utc(post.promoted_until)
        if promoted_until is not None and promoted_until > now:
            cfg = PROMOTION_TIER_CONFIG.get(post.promotion_tier or "")
            if cfg is not None:
                # Gentle organic lift; the guaranteed injected slots are the
                # real paid benefit, so we don't apply the full tier boost here.
                raw_boost = float(cfg["boost"])
                promo_mult = 1.0 + (raw_boost - 1.0) * PROMO_SCORE_WEIGHT

    score = (
        recency * 0.4 + engagement * 0.3 + net_score * 0.2 + tip_boost * 0.1
    ) * promo_mult
    return score


def _rank_candidates(
    posts: List[Post], mode: str, now: Optional[datetime] = None
) -> List[Post]:
    """Order an in-memory candidate list according to the requested feed mode."""
    if now is None:
        now = datetime.now(timezone.utc)
    if mode == FEED_MODE_TRENDING:
        return sorted(
            posts,
            key=lambda p: (
                post_engagement(p),
                _as_utc(p.created_at) or now,
                p.id or 0,
            ),
            reverse=True,
        )
    if mode == FEED_MODE_RANKED:
        return sorted(
            posts,
            key=lambda p: (compute_feed_score(p, now), p.id or 0),
            reverse=True,
        )
    # latest — newest first, tie-broken by id so order is deterministic.
    return sorted(
        posts,
        key=lambda p: (_as_utc(p.created_at) or now, p.id or 0),
        reverse=True,
    )


def _post_engagement_sql():
    """SQL expression mirroring :func:`post_engagement` for DB-side ordering."""
    return (
        func.coalesce(Post.reaction_count, 0)
        + func.coalesce(Post.reply_count, 0)
        + func.coalesce(Post.repost_count, 0)
        + func.coalesce(Post.tip_count, 0)
    )


def _apply_feed_candidate_window(statement, mode: str, limit: int):
    """Order + size a feed query to fetch the candidate pool for ``mode``.

    - ``latest``: newest-first, exactly ``limit`` rows (no re-ranking needed).
    - ``ranked``: newest-first over-fetch, re-scored in Python by
      recency/engagement so genuinely strong recent posts can outrank
      slightly-newer empty ones.
    - ``trending``: most-engaged-first over-fetch (within the caller's 24h
      window) so the real top posts surface instead of merely the most recent
      ones — this is what makes trending visibly differ from latest.
    """
    if mode == FEED_MODE_LATEST:
        return statement.order_by(Post.created_at.desc(), Post.id.desc()).limit(limit)
    fetch_limit = limit * FEED_CANDIDATE_MULTIPLIER
    if mode == FEED_MODE_TRENDING:
        return statement.order_by(
            _post_engagement_sql().desc(), Post.created_at.desc(), Post.id.desc()
        ).limit(fetch_limit)
    return statement.order_by(Post.created_at.desc(), Post.id.desc()).limit(fetch_limit)


async def get_active_promoted_posts(
    session: AsyncSession,
    viewer_user_id: Optional[int] = None,
    limit: int = MAX_PROMOTED_PER_PAGE,
    exclude_ids: Optional[Set[int]] = None,
    record_impressions: bool = True,
    author_ids: Optional[List[int]] = None,
) -> List[Post]:
    """Fetch currently-active promoted public posts for feed injection.

    Records an impression on each returned post's active promotion when
    ``record_impressions`` is True. Promoted posts are ordered by promotion
    tier strength then recency.

    When ``author_ids`` is given only promoted posts by those authors are
    candidates (the Following feed passes the viewer's follow list plus the
    viewer, so impressions are never recorded for posts that would then be
    discarded). An empty list yields no promoted posts.
    """
    now = datetime.now(timezone.utc)
    exclude_ids = set(exclude_ids or set())

    if author_ids is not None and not author_ids:
        return []

    statement = select(Post).where(
        Post.is_promoted == True,  # noqa: E712
        Post.promoted_until > now,
        Post.deleted == False,  # noqa: E712
        Post.reply_to_id == None,  # noqa: E711
        Post.visibility == PostVisibility.PUBLIC,
    )
    if author_ids is not None:
        statement = statement.where(Post.user_id.in_(list(author_ids)))
    if exclude_ids:
        statement = statement.where(Post.id.not_in(exclude_ids))
    if viewer_user_id:
        blocked_ids = await get_blocked_user_ids(session, viewer_user_id)
        if blocked_ids:
            statement = statement.where(Post.user_id.not_in(blocked_ids))

    # Over-fetch so we can rank by tier multiplier in Python.
    statement = statement.order_by(Post.promoted_until.desc()).limit(limit * 4)
    result = await session.exec(statement)
    candidates = list(result.all())

    tier_rank = {"premium": 3, "standard": 2, "basic": 1}
    candidates.sort(
        key=lambda p: (
            tier_rank.get(p.promotion_tier or "", 0),
            _as_utc(p.created_at) or now,
        ),
        reverse=True,
    )
    selected = candidates[:limit]

    if record_impressions and selected:
        for post in selected:
            promotion = await _get_active_promotion(session, post.id)
            if promotion is not None:
                promotion.impressions = (promotion.impressions or 0) + 1
        await session.commit()

    return selected


def _inject_promoted_posts(posts: List[Post], promoted: List[Post]) -> List[Post]:
    """Splice promoted posts into a ranked feed at fixed positions.

    Any organic occurrence of a promoted post is removed first so the post is
    lifted to its promoted slot rather than appearing twice.
    """
    if not promoted:
        return posts

    promoted_ids = {p.id for p in promoted}
    organic = [p for p in posts if p.id not in promoted_ids]

    # De-dupe the promoted list itself, preserving order.
    seen: Set[int] = set()
    queue: List[Post] = []
    for p in promoted:
        if p.id not in seen:
            seen.add(p.id)
            queue.append(p)

    result = list(organic)
    for pos in PROMOTED_INJECT_POSITIONS:
        if not queue:
            break
        promo = queue.pop(0)
        insert_at = min(pos, len(result))
        result.insert(insert_at, promo)
    return result


async def get_post_reactions(
    session: AsyncSession,
    post_id: int,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """
    Get all reactions on a post, grouped by emoji.

    Returns: [{"emoji": "heart", "count": 5, "users": [...]}]
    """
    statement = (
        select(
            Emoji.name,
            func.count(Reaction.id).label("count"),
        )
        .select_from(Reaction)
        .join(Emoji, Reaction.emoji_id == Emoji.id)
        .where(
            Reaction.post_id == post_id,
            Reaction.deleted == False,
            Emoji.name != RESERVED_DISLIKE_EMOJI,
        )
        .group_by(Emoji.name)
    )

    result = await session.exec(statement)

    reactions = []
    for row in result:
        reactions.append(
            {
                "emoji": row[0],
                "count": row[1],
            }
        )

    return reactions


async def tip_post(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    amount: Decimal,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> PostTip:
    """
    Send a scrip tip to a post's author.

    The gross ``amount`` is debited from the tipper. A platform fee (per the
    ``platform_tip_fee_percent`` monetization setting) is routed to the
    ``__treasury__`` account, and the remaining net amount is transferred to
    the post's author. A :class:`PostTip` record is created and the post's
    denormalized tip counters are updated.

    Raises:
        PostNotFoundError: post does not exist / is not visible
        PostTipInvalidAmountError: amount <= 0
        PostTipSelfTipError: tipping your own post
        PostTipAlreadyTippedError: user already tipped this post
        PostTipInsufficientBalanceError: tipper lacks sufficient scrip
    """
    from txwtf.core.scrip import (
        SCRIP_SYMBOL,
        ensure_scrip_currency,
        ensure_treasury_account,
        get_platform_fee_percent,
        platform_fee_amount,
        get_scrip_balance,
        _treasury_account_id,
        _user_scrip_account_id,
    )
    from txwtf.core.bank import Bank

    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialTipCreateAsUser)
    else:
        await authorize_database_session(session, PermissionCode.SocialTipCreate)

    # Normalize and validate the amount
    try:
        amount = Decimal(str(amount))
    except Exception:
        raise PostTipInvalidAmountError(amount)
    if amount <= 0:
        raise PostTipInvalidAmountError(amount)

    # Verify post exists and is accessible
    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    # Cannot tip your own post
    if post.user_id == user_id:
        raise PostTipSelfTipError(post_id)

    # One tip per user per post (enforced by uix_post_tip_user_post)
    existing_stmt = select(PostTip).where(
        PostTip.user_id == user_id,
        PostTip.post_id == post_id,
    )
    existing_result = await session.exec(existing_stmt)
    if existing_result.first() is not None:
        raise PostTipAlreadyTippedError(post_id)

    # Ensure scrip currency + treasury account exist
    await ensure_scrip_currency(session)
    await ensure_treasury_account(session)

    # Balance check before moving any money
    balance = await get_scrip_balance(session, user_id)
    if balance < amount:
        raise PostTipInsufficientBalanceError(post_id)

    # Compute platform fee
    fee_percent = await get_platform_fee_percent(session, "tip")
    fee_amount = platform_fee_amount(amount, fee_percent)
    if fee_amount < 0:
        fee_amount = Decimal("0")
    if fee_amount > amount:
        fee_amount = amount
    net_amount = amount - fee_amount

    bank = Bank(session)
    tipper_acct = await _user_scrip_account_id(session, user_id)
    author_acct = await _user_scrip_account_id(session, post.user_id)

    # Route the platform fee to the treasury, then the net amount to the author.
    if fee_amount > 0:
        treasury_acct = await _treasury_account_id(session)
        await bank.transfer(tipper_acct, treasury_acct, fee_amount, SCRIP_SYMBOL)
    if net_amount > 0:
        await bank.transfer(tipper_acct, author_acct, net_amount, SCRIP_SYMBOL)

    # Record the tip
    tip = PostTip(
        user_id=user_id,
        post_id=post_id,
        amount=amount,
        fee_amount=fee_amount,
        net_amount=net_amount,
    )
    session.add(tip)

    # Update denormalized counters on the post (tip_total tracks net to author)
    from sqlalchemy import update

    stmt = (
        update(Post)
        .where(Post.id == post_id)
        .values(
            tip_count=Post.tip_count + 1,
            tip_total_scrip=Post.tip_total_scrip + net_amount,
        )
    )
    await session.exec(stmt)

    # Notify the author
    create_notification = _get_create_notification()
    try:
        tipper = await _get_user_brief(session, user_id)
        tipper_name = (
            tipper.get("username", f"user{user_id}") if tipper else (f"user{user_id}")
        )
        await create_notification(
            session,
            post.user_id,
            NotificationType.POST_TIPPED,
            f"💰 @{tipper_name} tipped {amount} scrip on your post",
            related_id=post_id,
            related_type="post",
            extra_data={
                "post_id": post_id,
                "tipper_id": user_id,
                "amount": str(amount),
                "net_amount": str(net_amount),
            },
        )
    except Exception as exc:  # notification failures must not void the tip
        logger.warning("tip notification failed for post %s: %s", post_id, exc)

    await session.commit()
    await session.refresh(tip)
    await session.refresh(post)

    logger.info(
        "User %s tipped %s scrip (fee %s) on post %s",
        user_id,
        amount,
        fee_amount,
        post_id,
    )

    if emit_event:
        await _emit_tip_event(session, tip, post)

    return tip


async def get_post_tips(
    session: AsyncSession,
    post_id: int,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """
    Return tips on a post (tipper brief + gross amount), newest first.
    """
    statement = (
        select(PostTip)
        .where(PostTip.post_id == post_id)
        .order_by(col(PostTip.created_at).desc())
        .limit(limit)
    )
    result = await session.exec(statement)

    tips: List[Dict[str, Any]] = []
    for tip in result:
        tips.append(
            {
                "user": await _get_user_brief(session, tip.user_id),
                "amount": str(tip.amount),
                "created_at": (tip.created_at.isoformat() if tip.created_at else None),
            }
        )

    return tips


async def user_has_unlocked(
    session: AsyncSession,
    user_id: int,
    post_id: int,
) -> bool:
    """Return True if the given user has a PostUnlock record for the post."""
    stmt = select(PostUnlock).where(
        PostUnlock.user_id == user_id,
        PostUnlock.post_id == post_id,
    )
    result = await session.exec(stmt)
    return result.first() is not None


async def unlock_post(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> PostUnlock:
    """
    Pay to unlock a paid/locked post.

    The post's ``price_scrip`` is debited from the buyer. A platform fee (per
    the ``platform_unlock_fee_percent`` monetization setting) is routed to the
    ``__treasury__`` account and the net amount is transferred to the post's
    author. A :class:`PostUnlock` record is created and the post's denormalized
    unlock counters are updated.

    Raises:
        PostNotFoundError: post does not exist / is not visible
        PostUnlockNotPaidError: post is not paid content
        PostUnlockSelfUnlockError: unlocking your own post
        PostUnlockAlreadyUnlockedError: user already unlocked this post
        PostUnlockInsufficientBalanceError: buyer lacks sufficient scrip
    """
    from txwtf.core.scrip import (
        SCRIP_SYMBOL,
        ensure_scrip_currency,
        ensure_treasury_account,
        get_platform_fee_percent,
        platform_fee_amount,
        get_scrip_balance,
        _treasury_account_id,
        _user_scrip_account_id,
    )
    from txwtf.core.bank import Bank

    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialUnlockCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialUnlockCreate)

    # Verify post exists and is accessible
    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    # Must be paid content with a valid price
    if not post.is_paid_content or post.price_scrip is None or post.price_scrip <= 0:
        raise PostUnlockNotPaidError(post_id)

    # Cannot unlock your own post
    if post.user_id == user_id:
        raise PostUnlockSelfUnlockError(post_id)

    # One unlock per user per post (enforced by uix_post_unlock_user_post)
    existing_stmt = select(PostUnlock).where(
        PostUnlock.user_id == user_id,
        PostUnlock.post_id == post_id,
    )
    existing_result = await session.exec(existing_stmt)
    if existing_result.first() is not None:
        raise PostUnlockAlreadyUnlockedError(post_id)

    price = Decimal(str(post.price_scrip))

    # Ensure scrip currency + treasury account exist
    await ensure_scrip_currency(session)
    await ensure_treasury_account(session)

    # Balance check before moving any money
    balance = await get_scrip_balance(session, user_id)
    if balance < price:
        raise PostUnlockInsufficientBalanceError(post_id)

    # Compute platform fee
    fee_percent = await get_platform_fee_percent(session, "unlock")
    fee_amount = platform_fee_amount(price, fee_percent)
    if fee_amount < 0:
        fee_amount = Decimal("0")
    if fee_amount > price:
        fee_amount = price
    net_amount = price - fee_amount

    bank = Bank(session)
    buyer_acct = await _user_scrip_account_id(session, user_id)
    author_acct = await _user_scrip_account_id(session, post.user_id)

    # Route the platform fee to the treasury, then the net amount to the author.
    if fee_amount > 0:
        treasury_acct = await _treasury_account_id(session)
        await bank.transfer(buyer_acct, treasury_acct, fee_amount, SCRIP_SYMBOL)
    if net_amount > 0:
        await bank.transfer(buyer_acct, author_acct, net_amount, SCRIP_SYMBOL)

    # Record the unlock
    unlock = PostUnlock(
        user_id=user_id,
        post_id=post_id,
        amount_paid=price,
        fee_amount=fee_amount,
        net_amount=net_amount,
    )
    session.add(unlock)

    # Update denormalized counters on the post (revenue tracks net to author)
    from sqlalchemy import update

    stmt = (
        update(Post)
        .where(Post.id == post_id)
        .values(
            unlock_count=Post.unlock_count + 1,
            revenue_scrip=Post.revenue_scrip + net_amount,
        )
    )
    await session.exec(stmt)

    # Notify the author
    create_notification = _get_create_notification()
    try:
        buyer = await _get_user_brief(session, user_id)
        buyer_name = (
            buyer.get("username", f"user{user_id}") if buyer else (f"user{user_id}")
        )
        await create_notification(
            session,
            post.user_id,
            NotificationType.POST_UNLOCKED,
            f"🔓 @{buyer_name} unlocked your post for {price} scrip",
            related_id=post_id,
            related_type="post",
            extra_data={
                "post_id": post_id,
                "buyer_id": user_id,
                "amount": str(price),
                "net_amount": str(net_amount),
            },
        )
    except Exception as exc:  # notification failures must not void the unlock
        logger.warning("unlock notification failed for post %s: %s", post_id, exc)

    await session.commit()
    await session.refresh(unlock)
    await session.refresh(post)

    logger.info(
        "User %s unlocked post %s for %s scrip (fee %s)",
        user_id,
        post_id,
        price,
        fee_amount,
    )

    if emit_event:
        await _emit_unlock_event(session, unlock, post)

    return unlock


async def _get_active_promotion(
    session: AsyncSession, post_id: int
) -> Optional[PostPromotion]:
    """Return the most recent still-active PostPromotion for a post, or None."""
    now = datetime.now(timezone.utc)
    stmt = (
        select(PostPromotion)
        .where(
            PostPromotion.post_id == post_id,
            PostPromotion.expires_at > now,
        )
        .order_by(PostPromotion.expires_at.desc())
    )
    result = await session.exec(stmt)
    return result.first()


async def promote_post(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    tier: str,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> PostPromotion:
    """
    Purchase a paid promotion to boost a post in the ranked feed.

    The tier price (from monetization settings) is debited from the promoter
    and transferred 100% to the ``__treasury__`` account. A
    :class:`PostPromotion` record is created and the post's ``is_promoted`` /
    ``promoted_until`` / ``promotion_tier`` fields are set. The promoter must
    be the post's author (admins may act on behalf of any author).

    Raises:
        PostNotFoundError: post does not exist / is not visible
        PostPromotionInvalidTierError: tier name is not recognized
        PostPromotionNotAuthorError: promoter is not the post's author
        PostPromotionInsufficientBalanceError: promoter lacks sufficient scrip
    """
    from txwtf.core.scrip import (
        SCRIP_SYMBOL,
        ensure_scrip_currency,
        ensure_treasury_account,
        get_promotion_tier,
        get_scrip_balance,
        _treasury_account_id,
        _user_scrip_account_id,
    )
    from txwtf.core.bank import Bank

    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialPromoteCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialPromoteCreate)

    # Validate the tier up front.
    tier_cfg = await get_promotion_tier(session, tier)
    if tier_cfg is None:
        raise PostPromotionInvalidTierError(tier)

    # Verify post exists and is accessible.
    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    # Only the author may promote their own post (admin path excepted).
    if acting_user_id == user_id and post.user_id != user_id:
        raise PostPromotionNotAuthorError(post_id)

    price = Decimal(str(tier_cfg["price"]))

    await ensure_scrip_currency(session)
    await ensure_treasury_account(session)

    # The promoter pays; balance check before moving any money.
    promoter_id = post.user_id
    balance = await get_scrip_balance(session, promoter_id)
    if balance < price:
        raise PostPromotionInsufficientBalanceError(post_id)

    bank = Bank(session)
    if price > 0:
        promoter_acct = await _user_scrip_account_id(session, promoter_id)
        treasury_acct = await _treasury_account_id(session)
        await bank.transfer(promoter_acct, treasury_acct, price, SCRIP_SYMBOL)

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=int(tier_cfg["duration_hours"]))

    promotion = PostPromotion(
        post_id=post_id,
        user_id=promoter_id,
        amount_paid=price,
        promotion_tier=tier,
        started_at=now,
        expires_at=expires_at,
    )
    session.add(promotion)

    # Set the denormalized promotion flags on the post.
    from sqlalchemy import update

    stmt = (
        update(Post)
        .where(Post.id == post_id)
        .values(
            is_promoted=True,
            promoted_until=expires_at,
            promotion_tier=tier,
        )
    )
    await session.exec(stmt)

    await session.commit()
    await session.refresh(promotion)
    await session.refresh(post)

    logger.info(
        "User %s promoted post %s (tier=%s, price=%s, until=%s)",
        user_id,
        post_id,
        tier,
        price,
        expires_at,
    )

    if emit_event:
        await _emit_promote_event(session, promotion, post)

    return promotion


async def cancel_promotion(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Cancel a post's active promotion early. No refund is issued. Clears the
    post's promotion flags and expires the active :class:`PostPromotion`
    record. Only the author (or an admin) may cancel.

    Returns True if a promotion was cancelled, False if there was none.

    Raises:
        PostNotFoundError: post does not exist / is not visible
        PostPromotionNotAuthorError: caller is not the post's author
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialPromoteCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialPromoteCreate)

    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    if acting_user_id == user_id and post.user_id != user_id:
        raise PostPromotionNotAuthorError(post_id)

    promotion = await _get_active_promotion(session, post_id)

    now = datetime.now(timezone.utc)
    from sqlalchemy import update

    if promotion is not None:
        # End it at the start of the current second, not at `now` itself.
        # MySQL keeps DATETIME to whole seconds and rounds the fraction, so
        # `now` at hh:mm:27.6 is stored as hh:mm:28, and _get_active_promotion
        # (expires_at > now) would still find the cancelled promotion for up
        # to half a second. The truncated value is never later than `now` on
        # any backend.
        promotion.expires_at = now.replace(microsecond=0)
        session.add(promotion)

    stmt = (
        update(Post)
        .where(Post.id == post_id)
        .values(
            is_promoted=False,
            promoted_until=None,
            promotion_tier=None,
        )
    )
    await session.exec(stmt)
    await session.commit()

    return promotion is not None


async def get_promotion_stats(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    acting_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Return promotion stats (impressions, clicks, tier, timing) for a post's
    most recent promotion. Author-only.

    Raises:
        PostNotFoundError: post does not exist / is not visible
        PostPromotionNotAuthorError: caller is not the post's author
        PostPromotionNotFoundError: the post has never been promoted
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialPromoteReadAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialPromoteCreate)

    post = await get_post(session, post_id, user_id)
    if post is None:
        raise PostNotFoundError(post_id)

    if acting_user_id == user_id and post.user_id != user_id:
        raise PostPromotionNotAuthorError(post_id)

    # Most recent promotion (active or not).
    stmt = (
        select(PostPromotion)
        .where(PostPromotion.post_id == post_id)
        .order_by(PostPromotion.started_at.desc())
    )
    result = await session.exec(stmt)
    promotion = result.first()
    if promotion is None:
        raise PostPromotionNotFoundError(post_id)

    now = datetime.now(timezone.utc)
    expires_at = promotion.expires_at
    expires_cmp = expires_at
    if expires_cmp is not None and expires_cmp.tzinfo is None:
        expires_cmp = expires_cmp.replace(tzinfo=timezone.utc)
    is_active = expires_cmp is not None and expires_cmp > now

    return {
        "post_id": post_id,
        "tier": promotion.promotion_tier,
        "amount_paid": str(promotion.amount_paid),
        "impressions": promotion.impressions,
        "clicks": promotion.clicks,
        "started_at": promotion.started_at,
        "expires_at": expires_at,
        "is_active": is_active,
    }


async def record_promotion_click(
    session: AsyncSession,
    post_id: int,
    emit_event: bool = True,
) -> bool:
    """
    Record a click-through on a promoted post.

    Increments ``clicks`` on the post's most-recent active promotion so the
    author's promotion stats reflect engagement (impressions are already
    tracked by :func:`get_active_promoted_posts`). This is an engagement signal
    triggered by any viewer, so no author permission is required. Returns
    ``True`` when a click was recorded, ``False`` when the post has no active
    promotion.
    """
    promotion = await _get_active_promotion(session, post_id)
    if promotion is None:
        return False

    promotion.clicks = (promotion.clicks or 0) + 1
    session.add(promotion)
    await session.commit()
    return True


# ---------------------------------------------------------------------------
# Post & author analytics (POST_TYPES feature 10)
# ---------------------------------------------------------------------------

ANALYTICS_DEFAULT_RANGE_HOURS = 720  # 30 days
ANALYTICS_MAX_RANGE_HOURS = 24 * 365  # cap at one year


def _bucket_start(dt: datetime, bucket_size: str) -> datetime:
    """Truncate a datetime to the start of its hour/day bucket (UTC)."""
    dt = _as_utc(dt)
    if bucket_size == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _build_timeseries(events, bucket_size: str) -> List[Dict[str, Any]]:
    """Bucket ``events`` (a list of ``(datetime, amount_or_None)`` tuples) into
    a sorted time series. Each bucket is ``{timestamp, count, amount}`` where
    ``amount`` is the summed scrip (as a string) for revenue series."""
    buckets: Dict[datetime, Dict[str, Any]] = {}
    for ts, amount in events:
        if ts is None:
            continue
        key = _bucket_start(ts, bucket_size)
        b = buckets.setdefault(key, {"count": 0, "amount": Decimal("0")})
        b["count"] += 1
        if amount is not None:
            b["amount"] += Decimal(str(amount))
    out = []
    for key in sorted(buckets):
        out.append(
            {
                "timestamp": key,
                "count": buckets[key]["count"],
                "amount": str(buckets[key]["amount"]),
            }
        )
    return out


def _content_preview(content: Optional[str], limit: int = 100) -> str:
    """First ``limit`` characters of a post's content (single-line preview)."""
    text = (content or "").strip().replace("\n", " ")
    return text[:limit]


async def get_post_analytics(
    session: AsyncSession,
    post_id: int,
    requesting_user_id: int,
    time_range_hours: int = ANALYTICS_DEFAULT_RANGE_HOURS,
    bucket_size: str = "day",
) -> Dict[str, Any]:
    """
    Detailed analytics for a single post: engagement, revenue, time series,
    and traffic sources. Only the post's author (``SocialAnalyticsReadAsUser``)
    or an admin (``StatsUserView``) may access it.

    Raises:
        PostNotFoundError: post does not exist or is deleted
    """
    authorize_database_session = _get_authorize_database_session()
    bucket_size = "hour" if bucket_size == "hour" else "day"
    time_range_hours = max(1, min(int(time_range_hours), ANALYTICS_MAX_RANGE_HOURS))

    post = (await session.exec(select(Post).where(Post.id == post_id))).first()
    if post is None or post.deleted:
        raise PostNotFoundError(post_id)

    if post.user_id == requesting_user_id:
        await authorize_database_session(
            session, PermissionCode.SocialAnalyticsReadAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.StatsUserView)

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=time_range_hours)

    unique_viewers = (
        await session.exec(
            select(func.count(func.distinct(PostView.viewer_user_id))).where(
                PostView.post_id == post_id,
                PostView.viewer_user_id != None,  # noqa: E711
            )
        )
    ).one()
    anonymous_views = (
        await session.exec(
            select(func.count(PostView.id)).where(
                PostView.post_id == post_id,
                PostView.viewer_user_id == None,  # noqa: E711
            )
        )
    ).one()

    promotion_spend = (
        await session.exec(
            select(func.coalesce(func.sum(PostPromotion.amount_paid), 0)).where(
                PostPromotion.post_id == post_id
            )
        )
    ).one()
    promotion_spend = Decimal(str(promotion_spend or 0))

    # Time series (bucketed in Python so the queries stay dialect-agnostic).
    view_rows = (
        await session.exec(
            select(PostView.viewed_at).where(
                PostView.post_id == post_id, PostView.viewed_at >= since
            )
        )
    ).all()
    views_over_time = _build_timeseries([(v, None) for v in view_rows], bucket_size)

    tip_rows = (
        await session.exec(
            select(PostTip.created_at, PostTip.amount).where(
                PostTip.post_id == post_id, PostTip.created_at >= since
            )
        )
    ).all()
    unlock_rows = (
        await session.exec(
            select(PostUnlock.created_at, PostUnlock.amount_paid).where(
                PostUnlock.post_id == post_id, PostUnlock.created_at >= since
            )
        )
    ).all()
    revenue_events = [(r[0], r[1]) for r in tip_rows] + [
        (r[0], r[1]) for r in unlock_rows
    ]
    revenue_over_time = _build_timeseries(revenue_events, bucket_size)

    reaction_rows = (
        await session.exec(
            select(Reaction.created_at).where(
                Reaction.post_id == post_id,
                Reaction.deleted == False,  # noqa: E712
                Reaction.created_at >= since,
            )
        )
    ).all()
    reactions_over_time = _build_timeseries(
        [(r, None) for r in reaction_rows], bucket_size
    )

    ref_rows = list(
        (
            await session.exec(
                select(PostView.referrer, func.count(PostView.id))
                .where(PostView.post_id == post_id)
                .group_by(PostView.referrer)
                .order_by(func.count(PostView.id).desc())
                .limit(10)
            )
        ).all()
    )
    total_ref = sum(c for _, c in ref_rows) or 1
    top_referrers = [
        {
            "referrer": ref or "(direct)",
            "view_count": c,
            "percentage": round(c * 100.0 / total_ref, 2),
        }
        for ref, c in ref_rows
    ]

    # Peak hour (across all recorded views in range).
    hour_counts: Dict[datetime, int] = {}
    for v in view_rows:
        if v is not None:
            key = _bucket_start(v, "hour")
            hour_counts[key] = hour_counts.get(key, 0) + 1
    peak_hour = max(hour_counts, key=hour_counts.get) if hour_counts else None

    tip_total = Decimal(str(post.tip_total_scrip or 0))
    unlock_rev = Decimal(str(post.revenue_scrip or 0))
    total_revenue = tip_total + unlock_rev
    net_revenue = total_revenue - promotion_spend

    return {
        "post_id": post_id,
        "view_count": post.view_count or 0,
        "unique_viewers": int(unique_viewers or 0),
        "anonymous_views": int(anonymous_views or 0),
        "reaction_count": post.reaction_count or 0,
        "reply_count": post.reply_count or 0,
        "repost_count": post.repost_count or 0,
        "tip_count": post.tip_count or 0,
        "tip_total_scrip": str(tip_total),
        "unlock_count": post.unlock_count or 0,
        "unlock_revenue_scrip": str(unlock_rev),
        "total_revenue_scrip": str(total_revenue),
        "is_promoted": bool(post.is_promoted),
        "promotion_spend_scrip": str(promotion_spend),
        "net_revenue_scrip": str(net_revenue),
        "views_over_time": views_over_time,
        "revenue_over_time": revenue_over_time,
        "reactions_over_time": reactions_over_time,
        "top_referrers": top_referrers,
        "created_at": post.created_at,
        "peak_hour": peak_hour,
        "time_range_hours": time_range_hours,
        "bucket_size": bucket_size,
    }


async def get_author_analytics(
    session: AsyncSession,
    user_id: int,
    requesting_user_id: int,
    time_range_hours: int = ANALYTICS_DEFAULT_RANGE_HOURS,
) -> Dict[str, Any]:
    """
    Aggregate analytics across all of an author's (non-deleted) posts: totals,
    top posts, daily time series, and averages. Only the author themselves
    (``SocialAnalyticsReadAsUser``) or an admin (``StatsUserView``) may access.
    """
    authorize_database_session = _get_authorize_database_session()
    time_range_hours = max(1, min(int(time_range_hours), ANALYTICS_MAX_RANGE_HOURS))

    if user_id == requesting_user_id:
        await authorize_database_session(
            session, PermissionCode.SocialAnalyticsReadAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.StatsUserView)

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=time_range_hours)

    posts = list(
        (
            await session.exec(
                select(Post).where(
                    Post.user_id == user_id,
                    Post.deleted == False,  # noqa: E712
                )
            )
        ).all()
    )
    post_ids = [p.id for p in posts]

    total_posts = len(posts)
    total_views = sum(p.view_count or 0 for p in posts)
    total_reactions = sum(p.reaction_count or 0 for p in posts)
    total_replies = sum(p.reply_count or 0 for p in posts)
    total_tips_received = sum(
        (Decimal(str(p.tip_total_scrip or 0)) for p in posts), Decimal("0")
    )
    total_tip_count = sum(p.tip_count or 0 for p in posts)
    total_unlock_revenue = sum(
        (Decimal(str(p.revenue_scrip or 0)) for p in posts), Decimal("0")
    )
    total_unlock_count = sum(p.unlock_count or 0 for p in posts)

    total_promotion_spend = Decimal(
        str(
            (
                await session.exec(
                    select(func.coalesce(func.sum(PostPromotion.amount_paid), 0)).where(
                        PostPromotion.user_id == user_id
                    )
                )
            ).one()
            or 0
        )
    )
    total_revenue = total_tips_received + total_unlock_revenue
    net_revenue = total_revenue - total_promotion_spend

    def _summary(p: Post) -> Dict[str, Any]:
        tip = Decimal(str(p.tip_total_scrip or 0))
        unlock = Decimal(str(p.revenue_scrip or 0))
        return {
            "post_id": p.id,
            "content_preview": _content_preview(p.content),
            "created_at": p.created_at,
            "view_count": p.view_count or 0,
            "reaction_count": p.reaction_count or 0,
            "tip_total_scrip": str(tip),
            "revenue_scrip": str(unlock),
            "total_revenue": str(tip + unlock),
        }

    top_by_views = [
        _summary(p)
        for p in sorted(posts, key=lambda p: p.view_count or 0, reverse=True)[:10]
    ]
    top_by_revenue = [
        _summary(p)
        for p in sorted(
            posts,
            key=lambda p: Decimal(str(p.tip_total_scrip or 0))
            + Decimal(str(p.revenue_scrip or 0)),
            reverse=True,
        )[:10]
    ]
    top_by_engagement = [
        _summary(p)
        for p in sorted(
            posts,
            key=lambda p: (p.reaction_count or 0) + (p.reply_count or 0),
            reverse=True,
        )[:10]
    ]

    # Daily time series across the author's posts.
    views_over_time: List[Dict[str, Any]] = []
    revenue_over_time: List[Dict[str, Any]] = []
    if post_ids:
        view_rows = (
            await session.exec(
                select(PostView.viewed_at).where(
                    PostView.post_id.in_(post_ids), PostView.viewed_at >= since
                )
            )
        ).all()
        views_over_time = _build_timeseries([(v, None) for v in view_rows], "day")

        tip_rows = (
            await session.exec(
                select(PostTip.created_at, PostTip.amount).where(
                    PostTip.post_id.in_(post_ids), PostTip.created_at >= since
                )
            )
        ).all()
        unlock_rows = (
            await session.exec(
                select(PostUnlock.created_at, PostUnlock.amount_paid).where(
                    PostUnlock.post_id.in_(post_ids), PostUnlock.created_at >= since
                )
            )
        ).all()
        revenue_over_time = _build_timeseries(
            [(r[0], r[1]) for r in tip_rows] + [(r[0], r[1]) for r in unlock_rows],
            "day",
        )

    avg_views = (total_views / total_posts) if total_posts else 0.0
    avg_revenue = (total_revenue / total_posts) if total_posts else Decimal("0")
    avg_tips = (total_tips_received / total_posts) if total_posts else Decimal("0")

    return {
        "user_id": user_id,
        "total_posts": total_posts,
        "total_views": total_views,
        "total_reactions": total_reactions,
        "total_replies": total_replies,
        "total_tips_received": str(total_tips_received),
        "total_tip_count": total_tip_count,
        "total_unlock_revenue": str(total_unlock_revenue),
        "total_unlock_count": total_unlock_count,
        "total_promotion_spend": str(total_promotion_spend),
        "total_revenue": str(total_revenue),
        "net_revenue": str(net_revenue),
        "top_posts_by_views": top_by_views,
        "top_posts_by_revenue": top_by_revenue,
        "top_posts_by_engagement": top_by_engagement,
        "revenue_over_time": revenue_over_time,
        "views_over_time": views_over_time,
        "avg_views_per_post": round(avg_views, 2),
        "avg_revenue_per_post": str(avg_revenue),
        "avg_tips_per_post": str(avg_tips),
        "time_range_hours": time_range_hours,
    }


async def get_author_revenue_summary(
    session: AsyncSession,
    user_id: int,
    requesting_user_id: Optional[int] = None,
    time_range_hours: int = ANALYTICS_DEFAULT_RANGE_HOURS,
) -> Dict[str, Any]:
    """
    Quick revenue summary for an author: total tips, total unlocks, net
    revenue, and the single top-earning post. Author-only / admin-only.
    """
    authorize_database_session = _get_authorize_database_session()
    if requesting_user_id is None:
        requesting_user_id = user_id
    if user_id == requesting_user_id:
        await authorize_database_session(
            session, PermissionCode.SocialAnalyticsReadAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.StatsUserView)

    posts = list(
        (
            await session.exec(
                select(Post).where(
                    Post.user_id == user_id,
                    Post.deleted == False,  # noqa: E712
                )
            )
        ).all()
    )

    total_tips = sum(
        (Decimal(str(p.tip_total_scrip or 0)) for p in posts), Decimal("0")
    )
    total_unlocks = sum(
        (Decimal(str(p.revenue_scrip or 0)) for p in posts), Decimal("0")
    )
    promotion_spend = Decimal(
        str(
            (
                await session.exec(
                    select(func.coalesce(func.sum(PostPromotion.amount_paid), 0)).where(
                        PostPromotion.user_id == user_id
                    )
                )
            ).one()
            or 0
        )
    )
    total_revenue = total_tips + total_unlocks
    net_revenue = total_revenue - promotion_spend

    top_earner = None
    if posts:
        best = max(
            posts,
            key=lambda p: Decimal(str(p.tip_total_scrip or 0))
            + Decimal(str(p.revenue_scrip or 0)),
        )
        best_total = Decimal(str(best.tip_total_scrip or 0)) + Decimal(
            str(best.revenue_scrip or 0)
        )
        if best_total > 0:
            top_earner = {
                "post_id": best.id,
                "content_preview": _content_preview(best.content),
                "total_revenue": str(best_total),
            }

    return {
        "user_id": user_id,
        "total_tips_received": str(total_tips),
        "total_unlock_revenue": str(total_unlocks),
        "total_promotion_spend": str(promotion_spend),
        "total_revenue": str(total_revenue),
        "net_revenue": str(net_revenue),
        "top_earner": top_earner,
    }


async def expire_promotions(session: AsyncSession, limit: int = 500) -> int:
    """
    Clear expired promotion flags. Finds posts whose ``promoted_until`` is in
    the past but still flagged ``is_promoted`` and resets their promotion
    fields. Returns the number of posts cleared. Called by the background
    expiration job.
    """
    now = datetime.now(timezone.utc)
    stmt = (
        select(Post.id)
        .where(
            Post.is_promoted == True,  # noqa: E712
            Post.promoted_until != None,  # noqa: E711
            Post.promoted_until <= now,
        )
        .limit(limit)
    )
    result = await session.exec(stmt)
    post_ids = list(result.all())
    if not post_ids:
        return 0

    from sqlalchemy import update

    upd = (
        update(Post)
        .where(col(Post.id).in_(post_ids))
        .values(is_promoted=False, promoted_until=None, promotion_tier=None)
    )
    await session.exec(upd)
    await session.commit()

    logger.info("Cleared %d expired post promotions", len(post_ids))
    return len(post_ids)


def _attachment_withheld(user_file: UserFile, author_id: Optional[int]) -> bool:
    """Whether a listing must not hand out a URL for an attachment: a private
    file attached by someone other than its owner. Attaching one is refused
    (see ``_check_attachment_ids``); this keeps rows made before that check
    from serving signed URLs."""
    return bool(user_file.is_private) and user_file.user_id != author_id


async def get_post_attachments(
    session: AsyncSession,
    post_id: int,
) -> List[Dict[str, Any]]:
    """
    Get all attachments for a post with their file metadata.

    Includes deleted files with a deleted flag so the frontend can render a placeholder.
    A private file the post's author does not own gets the same placeholder.

    For large images (> 1MB), includes a preview_url field with a lower-resolution
    thumbnail that should be displayed in feeds. The full-resolution image is in url.

    Returns: List of attachment dicts with file info
    """
    statement = (
        select(PostAttachment, UserFile, Post.user_id)
        .join(UserFile, PostAttachment.user_file_id == UserFile.id)
        .join(Post, Post.id == PostAttachment.post_id)
        .where(PostAttachment.post_id == post_id)
        .order_by(PostAttachment.display_order)
    )

    result = await session.exec(statement)

    attachments = []
    for attachment, user_file, author_id in result:
        withheld = _attachment_withheld(user_file, author_id)
        if user_file.deleted or withheld:
            # Return a placeholder for deleted (or withheld) files
            attachments.append(
                {
                    "id": user_file.id,
                    "filename": (
                        "Unavailable file"
                        if withheld
                        else user_file.original_name or "Deleted file"
                    ),
                    "mime_type": (
                        "application/octet-stream"
                        if withheld
                        else user_file.mime_type or "application/octet-stream"
                    ),
                    "file_size": 0,
                    "url": None,
                    "preview_url": None,
                    "display_order": attachment.display_order,
                    "alt_text": None,
                    "description": None,
                    "deleted": True,
                }
            )
        else:
            # Build preview URL if thumbnail exists
            preview_url = None
            if user_file.preview_storage_key:
                preview_url = upload_url_for(
                    f"/uploads/{user_file.preview_storage_key}",
                    user_file.preview_storage_key,
                    user_file.is_private,
                )

            attachments.append(
                {
                    "id": user_file.id,
                    "filename": user_file.original_name,
                    "mime_type": user_file.mime_type,
                    "file_size": user_file.file_size,
                    "url": upload_url_for(
                        user_file.cached_url or f"/uploads/{user_file.storage_key}",
                        user_file.storage_key,
                        user_file.is_private,
                        file_id=user_file.id,
                    ),
                    "preview_url": preview_url,
                    "display_order": attachment.display_order,
                    "alt_text": user_file.alt_text,
                    "description": user_file.description,
                    "deleted": False,
                }
            )

    return attachments


async def get_dm_attachments(
    session: AsyncSession,
    message_id: int,
) -> List[Dict[str, Any]]:
    """
    Get all attachments for a direct message with their file metadata.

    Includes deleted files with a deleted flag so the frontend can render a placeholder.
    A private file the sender does not own gets the same placeholder.

    Returns: List of attachment dicts with file info
    """
    statement = (
        select(DMAttachment, UserFile, DirectMessage.sender_id)
        .join(UserFile, DMAttachment.user_file_id == UserFile.id)
        .join(DirectMessage, DirectMessage.id == DMAttachment.direct_message_id)
        .where(DMAttachment.direct_message_id == message_id)
        .order_by(DMAttachment.display_order)
    )

    result = await session.exec(statement)

    attachments = []
    for attachment, user_file, sender_id in result:
        withheld = _attachment_withheld(user_file, sender_id)
        if user_file.deleted or withheld:
            # Return a placeholder for deleted (or withheld) files
            attachments.append(
                {
                    "id": user_file.id,
                    "original_name": (
                        "Unavailable file"
                        if withheld
                        else user_file.original_name or "Deleted file"
                    ),
                    "mime_type": (
                        "application/octet-stream"
                        if withheld
                        else user_file.mime_type or "application/octet-stream"
                    ),
                    "file_size": 0,
                    "url": None,
                    "preview_url": None,
                    "display_order": attachment.display_order,
                    "alt_text": None,
                    "deleted": True,
                }
            )
        else:
            # Build preview URL if thumbnail exists
            preview_url = None
            if user_file.preview_storage_key:
                preview_url = upload_url_for(
                    f"/uploads/{user_file.preview_storage_key}",
                    user_file.preview_storage_key,
                    user_file.is_private,
                )

            attachments.append(
                {
                    "id": user_file.id,
                    "original_name": user_file.original_name,
                    "mime_type": user_file.mime_type,
                    "file_size": user_file.file_size,
                    "url": upload_url_for(
                        user_file.cached_url or f"/uploads/{user_file.storage_key}",
                        user_file.storage_key,
                        user_file.is_private,
                        file_id=user_file.id,
                    ),
                    "preview_url": preview_url,
                    "display_order": attachment.display_order,
                    "alt_text": user_file.alt_text,
                    "deleted": False,
                }
            )

    return attachments


async def has_user_reacted(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    emoji_name: Optional[str] = None,
) -> bool:
    """Check if user has reacted to a post."""
    statement = (
        select(Reaction.id)
        .join(Emoji, Reaction.emoji_id == Emoji.id)
        .where(
            Reaction.user_id == user_id,
            Reaction.post_id == post_id,
            Reaction.deleted == False,
        )
    )

    if emoji_name:
        statement = statement.where(Emoji.name == emoji_name)
    else:
        # A bare "did the user react?" check ignores the dislike signal, which
        # is a reaction row internally but not a like (POST_TYPES feature 7).
        statement = statement.where(Emoji.name != RESERVED_DISLIKE_EMOJI)

    result = await session.exec(statement)
    return result.first() is not None


async def has_user_reposted(
    session: AsyncSession,
    user_id: int,
    post_id: int,
) -> bool:
    """Check if user has reposted a post (non-deleted repost exists)."""
    statement = select(Post.id).where(
        Post.user_id == user_id,
        Post.repost_id == post_id,
        Post.deleted == False,
    )

    result = await session.exec(statement)
    return result.first() is not None


async def get_user_repost_id(
    session: AsyncSession,
    user_id: int,
    post_id: int,
) -> Optional[int]:
    """Get the ID of a user's repost of a post (for un-reposting)."""
    statement = select(Post.id).where(
        Post.user_id == user_id,
        Post.repost_id == post_id,
        Post.deleted == False,
    )

    result = await session.exec(statement)
    return result.first()


# =============================================================================
# Follow Operations
# =============================================================================


async def follow_user(
    session: AsyncSession,
    follower_id: int,
    following_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> Follow:
    """
    Follow a user.

    Args:
        follower_id: User who is following
        following_id: User being followed
        acting_user_id: User performing the action (for permission check)
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = follower_id

    if acting_user_id == follower_id:
        await authorize_database_session(
            session, PermissionCode.SocialFollowCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialFollowCreate)

    if follower_id == following_id:
        raise SocialError(ErrorCode.InvalidInput, "Cannot follow yourself")

    # Check if already following
    statement = select(Follow).where(
        Follow.follower_id == follower_id,
        Follow.following_id == following_id,
    )
    result = await session.exec(statement)
    existing = result.first()

    if existing:
        return existing  # Already following

    # Create follow
    follow = Follow(
        follower_id=follower_id,
        following_id=following_id,
    )
    session.add(follow)
    await session.commit()
    await session.refresh(follow)

    logger.info(f"User {follower_id} followed user {following_id}")

    if emit_event:
        await _emit_follow_event(session, follow, EventType.FOLLOW_CREATED)

    return follow


async def unfollow_user(
    session: AsyncSession,
    follower_id: int,
    following_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Unfollow a user.
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = follower_id

    if acting_user_id == follower_id:
        await authorize_database_session(
            session, PermissionCode.SocialFollowDeleteAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialFollowDelete)

    statement = select(Follow).where(
        Follow.follower_id == follower_id,
        Follow.following_id == following_id,
    )
    result = await session.exec(statement)
    follow = result.first()

    if follow is None:
        return False

    await session.delete(follow)
    await session.commit()

    logger.info(f"User {follower_id} unfollowed user {following_id}")

    if emit_event:
        await _emit_follow_event(session, follow, EventType.FOLLOW_DELETED)

    return True


async def is_following(
    session: AsyncSession,
    follower_id: int,
    following_id: int,
) -> bool:
    """Check if one user follows another."""
    statement = select(Follow.id).where(
        Follow.follower_id == follower_id,
        Follow.following_id == following_id,
    )
    result = await session.exec(statement)
    return result.first() is not None


async def get_followers(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[int], int]:
    """
    Get users following this user.

    Returns: (list of user IDs, total count)
    """
    # Get count
    count_stmt = select(func.count(Follow.id)).where(Follow.following_id == user_id)
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get followers
    statement = (
        select(Follow.follower_id)
        .where(Follow.following_id == user_id)
        .order_by(Follow.created_at.desc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(statement)
    follower_ids = result.all()

    return list(follower_ids), total


async def get_following(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[int], int]:
    """
    Get users this user is following.

    Returns: (list of user IDs, total count)
    """
    # Get count
    count_stmt = select(func.count(Follow.id)).where(Follow.follower_id == user_id)
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get following
    statement = (
        select(Follow.following_id)
        .where(Follow.follower_id == user_id)
        .order_by(Follow.created_at.desc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(statement)
    following_ids = result.all()

    return list(following_ids), total


async def get_friends(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[int], int]:
    """
    Get a user's friends.

    A "friend" is a mutual follow: two accounts that each follow one another.
    Friends can see each other's private posts.

    Returns: (list of friend user IDs, total count)
    """
    # Users this user follows
    following_stmt = select(Follow.following_id).where(Follow.follower_id == user_id)
    following_result = await session.exec(following_stmt)
    following_ids = set(following_result.all())

    # Users following this user
    follower_stmt = select(Follow.follower_id).where(Follow.following_id == user_id)
    follower_result = await session.exec(follower_stmt)
    follower_ids = set(follower_result.all())

    # Friends are the intersection (mutual follows)
    friend_ids = sorted(following_ids & follower_ids)
    total = len(friend_ids)

    return friend_ids[offset : offset + limit], total


async def are_friends(
    session: AsyncSession,
    user_a_id: int,
    user_b_id: int,
) -> bool:
    """Check if two users are friends (follow each other)."""
    if user_a_id == user_b_id:
        return False
    a_follows_b = await is_following(session, user_a_id, user_b_id)
    if not a_follows_b:
        return False
    return await is_following(session, user_b_id, user_a_id)


# =============================================================================
# Timeline Operations
# =============================================================================


async def get_home_timeline(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
    after_id: Optional[int] = None,
    mode: str = DEFAULT_FEED_MODE,
) -> List[Post]:
    """
    Get the home ("Following") timeline for a user.

    This feed is following-only (issue #10). It contains top-level posts
    authored by:

    - accounts the viewer follows, and
    - the viewer themself.

    Nobody else's posts appear here; the public firehose lives in
    :func:`get_public_timeline`.

    Visibility rules for followed authors:

    - ``public`` and ``followers`` posts are always included
    - ``private`` posts are included only when the follow is mutual (the
      same rule :func:`_can_view_post` applies everywhere else)
    - ``unlisted`` and ``group`` posts are never surfaced in the feed

    The viewer's own posts are included regardless of visibility (when the
    viewer follows at least one account).

    A viewer who follows nobody gets an empty list -- own posts included --
    rather than falling back to the public feed; the SPA shows its
    "not following anyone yet" empty state in that case.

    Excludes:
    - Posts from blocked users
    - Replies
    - Deleted posts

    ``mode`` selects the ordering strategy (feature 8):
    - ``ranked``: composite recency/engagement/score ranking (default)
    - ``latest``: strict reverse-chronological
    - ``trending``: most-engaged posts from the last 24h

    Promoted posts are injected on the first page of a ranked/trending feed
    as they are for the public timeline, but only when their author is a
    followed account (or the viewer); a stranger's promotion never buys a
    slot in the Following feed.
    """
    mode = normalize_feed_mode(mode)
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.SocialTimelineReadAsUser)

    # Get list of users this user follows
    following_stmt = select(Follow.following_id).where(Follow.follower_id == user_id)
    following_result = await session.exec(following_stmt)
    following_ids = list(following_result.all())
    if not following_ids:
        # Following nobody: the feed is empty, not the public firehose.
        return []

    # Get list of blocked users
    blocked_ids = await get_blocked_user_ids(session, user_id)

    # Build query: own posts (any visibility) plus followed authors' feed-
    # eligible posts. Private posts from followed authors are narrowed to
    # mutual follows by _can_view_post below.
    statement = select(Post).where(
        or_(
            Post.user_id == user_id,
            and_(
                Post.user_id.in_(following_ids),
                Post.visibility.in_(
                    [
                        PostVisibility.PUBLIC,
                        PostVisibility.FOLLOWERS,
                        PostVisibility.PRIVATE,
                    ]
                ),
            ),
        ),
        Post.deleted == False,
        Post.reply_to_id == None,  # Don't show replies in main timeline
    )

    # Exclude blocked users
    if blocked_ids:
        statement = statement.where(Post.user_id.not_in(blocked_ids))

    # Content-filter by the viewer's read level (POST_TYPES feature 7).
    read_level = await get_user_read_level(session, user_id)
    statement = statement.where(_read_level_condition(user_id, read_level))

    # Cursor pagination
    if before_id:
        statement = statement.where(Post.id < before_id)
    if after_id:
        statement = statement.where(Post.id > after_id)

    now = datetime.now(timezone.utc)
    if mode == FEED_MODE_TRENDING:
        statement = statement.where(
            Post.created_at >= now - timedelta(hours=TRENDING_WINDOW_HOURS)
        )

    # For ranked/trending we over-fetch candidates and rank in Python.
    statement = _apply_feed_candidate_window(statement, mode, limit)

    result = await session.exec(statement)
    posts = list(result.all())

    # Filter by visibility (private posts from followed authors require a
    # mutual follow; _can_view_post enforces that).
    visible_posts = []
    for post in posts:
        if await _can_view_post(session, post, user_id):
            visible_posts.append(post)

    ranked = _rank_candidates(visible_posts, mode, now)[:limit]

    # Inject promoted posts on the first page of a ranked/trending feed,
    # restricted to authors who belong in this feed (followed accounts and
    # the viewer). The Following feed never shows a stranger's promotion.
    if mode != FEED_MODE_LATEST and not before_id and not after_id:
        promoted = await get_active_promoted_posts(
            session,
            viewer_user_id=user_id,
            author_ids=following_ids + [user_id],
        )
        promoted = [p for p in promoted if await _can_view_post(session, p, user_id)]
        ranked = _inject_promoted_posts(ranked, promoted)[:limit]

    return ranked


async def get_friends_timeline(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
    after_id: Optional[int] = None,
    mode: str = DEFAULT_FEED_MODE,
) -> List[Post]:
    """
    Get the friends timeline for a user.

    A friend is a mutual follow (both accounts follow each other). This feed
    shows public AND private posts authored only by the user's friends.

    Excludes:
    - Posts from blocked users
    - Replies

    ``mode`` selects the ordering strategy (feature 8):
    - ``ranked``: composite recency/engagement/score ranking (default)
    - ``latest``: strict reverse-chronological
    - ``trending``: most-engaged posts from the last 24h
    """
    mode = normalize_feed_mode(mode)
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.SocialTimelineReadAsUser)

    # All friends (mutual follows). Pass a large limit so the feed considers
    # every friend, not just the first page.
    friend_ids, _ = await get_friends(session, user_id, limit=1_000_000, offset=0)
    if not friend_ids:
        return []

    # Get list of blocked users
    blocked_ids = await get_blocked_user_ids(session, user_id)

    statement = select(Post).where(
        Post.user_id.in_(friend_ids),
        Post.deleted == False,
        Post.reply_to_id == None,  # Don't show replies in the friends timeline
        Post.visibility.in_(
            [
                PostVisibility.PUBLIC,
                PostVisibility.FOLLOWERS,
                PostVisibility.PRIVATE,
            ]
        ),
    )

    # Exclude blocked users
    if blocked_ids:
        statement = statement.where(Post.user_id.not_in(blocked_ids))

    # Content-filter by the viewer's read level (POST_TYPES feature 7).
    read_level = await get_user_read_level(session, user_id)
    statement = statement.where(_read_level_condition(user_id, read_level))

    # Cursor pagination
    if before_id:
        statement = statement.where(Post.id < before_id)
    if after_id:
        statement = statement.where(Post.id > after_id)

    now = datetime.now(timezone.utc)
    if mode == FEED_MODE_TRENDING:
        statement = statement.where(
            Post.created_at >= now - timedelta(hours=TRENDING_WINDOW_HOURS)
        )

    # For ranked/trending we over-fetch candidates and rank in Python.
    statement = _apply_feed_candidate_window(statement, mode, limit)

    result = await session.exec(statement)
    posts = list(result.all())

    # Filter by visibility (mutual-follow check happens in _can_view_post)
    visible_posts = []
    for post in posts:
        if await _can_view_post(session, post, user_id):
            visible_posts.append(post)

    return _rank_candidates(visible_posts, mode, now)[:limit]


async def get_user_timeline(
    session: AsyncSession,
    profile_user_id: int,
    viewer_user_id: Optional[int] = None,
    include_replies: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Post], int]:
    """
    Get timeline for a specific user's profile.
    """
    # Base query
    conditions = [
        Post.user_id == profile_user_id,
        Post.deleted == False,
    ]

    if not include_replies:
        conditions.append(Post.reply_to_id == None)

    # Content-filter by the viewer's read level (POST_TYPES feature 7). The
    # profile owner always sees their own posts via the author bypass.
    read_level = await get_user_read_level(session, viewer_user_id)
    conditions.append(_read_level_condition(viewer_user_id, read_level))

    # Count
    count_stmt = select(func.count(Post.id)).where(*conditions)
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get posts
    statement = (
        select(Post)
        .where(*conditions)
        .order_by(Post.created_at.desc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(statement)
    posts = list(result.all())

    # Filter by visibility
    visible_posts = []
    for post in posts:
        if await _can_view_post(session, post, viewer_user_id):
            visible_posts.append(post)

    return visible_posts, total


async def get_public_timeline(
    session: AsyncSession,
    limit: int = 50,
    before_id: Optional[int] = None,
    viewer_user_id: Optional[int] = None,
    mode: str = DEFAULT_FEED_MODE,
) -> List[Post]:
    """
    Get public timeline of all public posts.

    Args:
        session: Database session
        limit: Max posts to return
        before_id: Cursor for pagination
        viewer_user_id: If provided, filter out posts from blocked users
        mode: Feed ordering strategy (``ranked`` | ``latest`` | ``trending``)
    """
    mode = normalize_feed_mode(mode)
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.SocialTimelineReadAsUser)

    statement = select(Post).where(
        Post.visibility == PostVisibility.PUBLIC,
        Post.deleted == False,
        Post.reply_to_id == None,  # Don't show replies in public timeline
    )

    # Filter out blocked users if viewer is authenticated
    if viewer_user_id:
        blocked_ids = await get_blocked_user_ids(session, viewer_user_id)
        if blocked_ids:
            statement = statement.where(Post.user_id.not_in(blocked_ids))

    # Content-filter by the viewer's read level (POST_TYPES feature 7).
    read_level = await get_user_read_level(session, viewer_user_id)
    statement = statement.where(_read_level_condition(viewer_user_id, read_level))

    if before_id:
        statement = statement.where(Post.id < before_id)

    now = datetime.now(timezone.utc)
    if mode == FEED_MODE_TRENDING:
        statement = statement.where(
            Post.created_at >= now - timedelta(hours=TRENDING_WINDOW_HOURS)
        )

    statement = _apply_feed_candidate_window(statement, mode, limit)

    result = await session.exec(statement)
    posts = list(result.all())

    ranked = _rank_candidates(posts, mode, now)[:limit]

    # Inject promoted posts on the first page of a ranked/trending feed.
    if mode != FEED_MODE_LATEST and not before_id:
        promoted = await get_active_promoted_posts(
            session,
            viewer_user_id=viewer_user_id,
        )
        ranked = _inject_promoted_posts(ranked, promoted)[:limit]

    return ranked


async def get_hashtag_timeline(
    session: AsyncSession,
    tag_name: str,
    viewer_user_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
    public_only: bool = False,
) -> Tuple[List[Post], int]:
    """
    Get posts with a specific hashtag.

    Args:
        session: Database session
        tag_name: The hashtag name
        viewer_user_id: Count and list only the posts this viewer may see
            (see ``_post_visible_condition``), leaving out other authors'
            unlisted posts; if provided, also filter out posts from blocked
            users
        limit: Max posts to return
        offset: Pagination offset
        public_only: Count and return only public posts (the anonymous feed),
            leaving out unlisted ones too
    """
    # Get tag
    tag_stmt = select(Tag).where(Tag.name == tag_name.lower())
    tag_result = await session.exec(tag_stmt)
    tag = tag_result.first()

    if tag is None:
        return [], 0

    # Get blocked user IDs if viewer is authenticated
    blocked_ids = set()
    if viewer_user_id:
        blocked_ids = await get_blocked_user_ids(session, viewer_user_id)

    # Visibility is filtered in SQL for both the count and the page, so the
    # total (and the caller's ``has_more``) only counts posts the viewer can
    # see, and offsets page through visible posts alone. Unlisted posts are
    # reachable by link but, as in the other timelines, are not listed here
    # except to their author.
    listed_cond = Post.visibility != PostVisibility.UNLISTED
    if viewer_user_id is not None:
        listed_cond = or_(listed_cond, Post.user_id == viewer_user_id)
    visible_cond = and_(_post_visible_condition(viewer_user_id), listed_cond)

    # Count (excluding blocked). Must apply the SAME filters as the page query
    # below — in particular ``Post.deleted == False`` — so the total does not
    # leak the existence of deleted (or otherwise non-listed) posts (#security).
    count_stmt = (
        select(func.count(PostTag.id))
        .join(Post, PostTag.post_id == Post.id)
        .where(PostTag.tag_id == tag.id, Post.deleted == False, visible_cond)
    )
    if blocked_ids:
        count_stmt = count_stmt.where(Post.user_id.not_in(blocked_ids))

    # Content-filter by the viewer's read level (POST_TYPES feature 7).
    read_level = await get_user_read_level(session, viewer_user_id)
    read_cond = _read_level_condition(viewer_user_id, read_level)
    count_stmt = count_stmt.where(read_cond)
    if public_only:
        count_stmt = count_stmt.where(Post.visibility == PostVisibility.PUBLIC)
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get posts. Replies are included in hashtag timelines because the tag
    # is an explicit signal that the author wanted the post discoverable by
    # that tag, regardless of whether it's a top-level post or a reply.
    statement = (
        select(Post)
        .join(PostTag, Post.id == PostTag.post_id)
        .where(
            PostTag.tag_id == tag.id,
            Post.deleted == False,
            read_cond,
            visible_cond,
        )
    )

    # Filter out blocked users
    if blocked_ids:
        statement = statement.where(Post.user_id.not_in(blocked_ids))
    if public_only:
        statement = statement.where(Post.visibility == PostVisibility.PUBLIC)

    statement = statement.order_by(Post.created_at.desc()).offset(offset).limit(limit)

    result = await session.exec(statement)
    posts = list(result.all())

    # visible_cond already narrowed the page; _can_view_post stays the
    # authoritative per-post check.
    visible_posts = []
    for post in posts:
        if await _can_view_post(session, post, viewer_user_id):
            visible_posts.append(post)

    return visible_posts, total


async def get_tag(
    session: AsyncSession,
    tag_name: str,
) -> Optional[Tag]:
    """Get a tag by name."""
    stmt = select(Tag).where(Tag.name == tag_name.lower())
    result = await session.exec(stmt)
    return result.first()


async def get_tag_by_id(
    session: AsyncSession,
    tag_id: int,
) -> Optional[Tag]:
    """Get a tag by ID."""
    stmt = select(Tag).where(Tag.id == tag_id)
    result = await session.exec(stmt)
    return result.first()


async def list_tags(
    session: AsyncSession,
    limit: int = 100,
    offset: int = 0,
    order_by: str = "count",  # "count", "name", "created"
    order_desc: bool = True,
    search: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    List all tags with their post counts.

    Args:
        session: Database session
        limit: Maximum number of tags to return
        offset: Number of tags to skip
        order_by: How to sort: "count" (post count), "name" (alphabetical), "created" (time created)
        order_desc: Whether to sort descending
        search: Optional name filter (case-insensitive substring match)

    Returns:
        Tuple of (list of tag dicts with post counts, total count)
    """
    # Build filter conditions
    conditions = []
    if search:
        conditions.append(Tag.name.ilike(f"%{search}%"))

    # Count total tags
    count_stmt = select(func.count()).select_from(Tag)
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Build query with post count
    post_count_subquery = (
        select(PostTag.tag_id, func.count(PostTag.post_id).label("post_count"))
        .group_by(PostTag.tag_id)
        .subquery()
    )

    stmt = select(
        Tag, func.coalesce(post_count_subquery.c.post_count, 0).label("post_count")
    ).outerjoin(post_count_subquery, Tag.id == post_count_subquery.c.tag_id)

    if conditions:
        stmt = stmt.where(*conditions)

    # Apply ordering
    if order_by == "count":
        order_col = func.coalesce(post_count_subquery.c.post_count, 0)
    elif order_by == "name":
        order_col = Tag.name
    else:  # created
        order_col = Tag.created_at

    if order_desc:
        stmt = stmt.order_by(order_col.desc())
    else:
        stmt = stmt.order_by(order_col.asc())

    stmt = stmt.offset(offset).limit(limit)

    result = await session.exec(stmt)
    rows = result.all()

    # Collect group IDs to fetch names
    from txwtf.core import get_group

    tags = []
    for row in rows:
        tag = row[0]
        post_count = row[1]

        # Get owner group name if tag is group-owned
        owner_group_name = None
        if tag.owner_group_id:
            group = await get_group(session, group_id=tag.owner_group_id)
            if group:
                owner_group_name = group.name

        # Get owner username if tag is user-owned
        owner_username = None
        if tag.owner_user_id:
            owner = await _get_user_brief(session, tag.owner_user_id)
            if owner:
                owner_username = owner.get("username")

        tags.append(
            {
                "id": tag.id,
                "name": tag.name,
                "slug": tag.slug,
                "description": tag.description,
                "owner_user_id": tag.owner_user_id,
                "owner_username": owner_username,
                "owner_group_id": tag.owner_group_id,
                "owner_group_name": owner_group_name,
                "pinned_post_id": tag.pinned_post_id,
                "created_at": tag.created_at,
                "last_used_at": tag.last_used_at,
                "post_count": post_count,
            }
        )

    return tags, total


async def update_tag(
    session: AsyncSession,
    tag_id: int,
    user_id: int,
    description: Optional[str] = None,
    pinned_post_id: Optional[int] = ...,
) -> Optional[Tag]:
    """
    Update a tag's description or pinned post.

    Only the tag owner (user or group member) can update.

    ``pinned_post_id`` uses ``...`` (Ellipsis) as its "not provided" sentinel,
    the same convention as :func:`admin_update_tag`. Leave it at the default
    to keep the current pin, pass ``None`` to clear the pin, or pass a post id
    to pin that post. A post id that does not carry this tag leaves the
    current pin unchanged.
    """
    tag = await get_tag_by_id(session, tag_id)
    if tag is None:
        return None

    # Check ownership
    if not await _is_tag_owner(session, tag, user_id):
        return None

    if description is not None:
        # Hashtag descriptions are Quill HTML rendered with innerHTML by the
        # SPA; strip anything outside the rich-text allow-list before storing.
        tag.description = sanitize_html(description)

    if pinned_post_id is not ...:
        if pinned_post_id is None:
            tag.pinned_post_id = None
        else:
            # Verify pinned post exists and has this hashtag
            post_tag_stmt = select(PostTag).where(
                PostTag.tag_id == tag_id,
                PostTag.post_id == pinned_post_id,
            )
            result = await session.exec(post_tag_stmt)
            if result.first():
                tag.pinned_post_id = pinned_post_id

    await session.commit()
    await session.refresh(tag)
    return tag


async def transfer_tag_ownership(
    session: AsyncSession,
    tag_id: int,
    current_user_id: int,
    new_owner_user_id: Optional[int] = None,
    new_owner_group_id: Optional[int] = None,
) -> Optional[Tag]:
    """
    Transfer ownership of a tag to another user or group.

    Only the current owner can transfer. Setting both to None clears ownership.
    """
    tag = await get_tag_by_id(session, tag_id)
    if tag is None:
        return None

    # Check current ownership
    if not await _is_tag_owner(session, tag, current_user_id):
        return None

    old_user_id = tag.owner_user_id
    old_group_id = tag.owner_group_id
    tag.owner_user_id = new_owner_user_id
    tag.owner_group_id = new_owner_group_id

    await record_ownership_event(
        session,
        entity_type="tag",
        entity_id=tag_id,
        action="transferred",
        from_user_id=old_user_id,
        from_group_id=old_group_id,
        to_user_id=new_owner_user_id,
        to_group_id=new_owner_group_id,
        performed_by_user_id=current_user_id,
    )

    await session.commit()
    await session.refresh(tag)
    return tag


async def _is_tag_owner(
    session: AsyncSession,
    tag: Tag,
    user_id: int,
) -> bool:
    """Check if user owns a tag (directly or through group admin status)."""
    # Direct ownership
    if tag.owner_user_id == user_id:
        return True

    # Group ownership - check if user is a group admin
    if tag.owner_group_id is not None:
        # Use internal functions that don't require authorization
        # since this is an access control check
        from txwtf.core import _is_user_in_group, _is_user_group_admin

        # Must be both in the group AND a group admin to manage hashtags
        try:
            in_group = await _is_user_in_group(session, tag.owner_group_id, user_id)
            if in_group:
                is_admin = await _is_user_group_admin(
                    session, tag.owner_group_id, user_id
                )
                return is_admin
        except Exception:
            # If group doesn't exist or other error, user is not an owner
            pass

    return False


# =============================================================================
# Custom Emoji Operations
# =============================================================================


EMOJI_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_+-]{1,64}$")


def _normalize_emoji_name(name: str) -> str:
    """Normalize an emoji shortcode name (strip colons/whitespace, lowercase)."""
    if name is None:
        return ""
    name = name.strip().strip(":").strip().lower()
    return name


async def get_emoji_by_id(session: AsyncSession, emoji_id: int) -> Optional[Emoji]:
    """Fetch an emoji by id."""
    statement = select(Emoji).where(Emoji.id == emoji_id, Emoji.deleted == False)
    result = await session.exec(statement)
    return result.first()


async def get_emoji_by_name(session: AsyncSession, name: str) -> Optional[Emoji]:
    """Fetch an emoji by its normalized name."""
    name = _normalize_emoji_name(name)
    if not name:
        return None
    statement = select(Emoji).where(Emoji.name == name, Emoji.deleted == False)
    result = await session.exec(statement)
    return result.first()


async def create_custom_emoji(
    session: AsyncSession,
    user_id: int,
    name: str,
    image_url: Optional[str] = None,
    unicode_char: Optional[str] = None,
    description: Optional[str] = None,
) -> Emoji:
    """
    Create a custom emoji owned by ``user_id``.

    The name must be unique and contain only ``[a-zA-Z0-9_+-]`` (1-64 chars).
    An emoji must have either an image URL or a unicode character.
    Raises ValueError on validation failures.
    """
    name = _normalize_emoji_name(name)
    if not name or not EMOJI_NAME_PATTERN.match(name):
        raise ValueError(
            "Emoji name must be 1-64 characters of letters, digits, "
            "underscore, plus or minus."
        )

    if image_url:
        image_url = image_url.strip()
        if not (image_url.startswith("http://") or image_url.startswith("https://")):
            raise ValueError("Emoji image URL must be an http(s) URL.")

    if not image_url and not unicode_char:
        raise ValueError(
            "An emoji requires either an image URL or a unicode character."
        )

    existing = await get_emoji_by_name(session, name)
    if existing is not None:
        raise ValueError(f"An emoji named ':{name}:' already exists.")

    # The image is copied into this instance's storage on its first request
    # (emoji_images.load_emoji_image) or by ``txwtf copy-emoji-images``.
    emoji = Emoji(
        name=name,
        shortcode=name,
        url=image_url or None,
        source_url=image_url or None,
        unicode=unicode_char or None,
        description=(description.strip() if description else None),
        added_by_user_id=user_id,
        enabled=True,
        custom=True,
        owner_user_id=user_id,
    )
    session.add(emoji)
    await session.commit()
    await session.refresh(emoji)

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji.id,
        action="created",
        to_user_id=user_id,
        performed_by_user_id=user_id,
    )
    await session.commit()

    return emoji


async def list_emojis(
    session: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    search: Optional[str] = None,
) -> Tuple[List[Emoji], int]:
    """
    List enabled custom emojis (for the picker/directory).

    Returns ``(emojis, total)``.
    """
    conditions = [
        Emoji.deleted == False,
        Emoji.enabled == True,
        Emoji.custom == True,
    ]
    if search:
        conditions.append(Emoji.name.ilike(f"%{search.strip().lower()}%"))

    count_stmt = select(func.count()).select_from(Emoji).where(*conditions)
    total = (await session.exec(count_stmt)).one()

    statement = (
        select(Emoji)
        .where(*conditions)
        .order_by(Emoji.name.asc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.exec(statement)
    return list(result.all()), total


async def get_user_emojis(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
    search: Optional[str] = None,
) -> Tuple[List[Emoji], int]:
    """
    List custom emojis owned by ``user_id``.

    Returns ``(emojis, total)``.
    """
    conditions = [
        Emoji.deleted == False,
        Emoji.custom == True,
        Emoji.owner_user_id == user_id,
    ]
    if search:
        conditions.append(Emoji.name.ilike(f"%{search.strip().lower()}%"))

    count_stmt = select(func.count()).select_from(Emoji).where(*conditions)
    total = (await session.exec(count_stmt)).one()

    statement = (
        select(Emoji)
        .where(*conditions)
        .order_by(Emoji.name.asc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.exec(statement)
    return list(result.all()), total


async def update_custom_emoji(
    session: AsyncSession,
    emoji_id: int,
    user_id: int,
    image_url: Optional[str] = None,
    unicode_char: Optional[str] = None,
    description: Optional[str] = None,
) -> Optional[Emoji]:
    """
    Update a custom emoji's image/unicode/description.

    Only the owner can update. Returns None if not found or not owned.
    """
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None or not emoji.custom:
        return None

    if not await _is_emoji_owner(session, emoji, user_id):
        return None

    if image_url is not None:
        image_url = image_url.strip()
        if not emoji_images.is_unchanged_image_url(emoji, image_url):
            if image_url and not (
                image_url.startswith("http://") or image_url.startswith("https://")
            ):
                raise ValueError("Emoji image URL must be an http(s) URL.")
            emoji_images.set_image_source(emoji, image_url or None)

    if unicode_char is not None:
        emoji.unicode = unicode_char or None

    if description is not None:
        emoji.description = description.strip() or None

    if not emoji.url and not emoji.unicode:
        raise ValueError(
            "An emoji requires either an image URL or a unicode character."
        )

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji_id,
        action="edited",
        from_user_id=emoji.owner_user_id,
        from_group_id=emoji.owner_group_id,
        to_user_id=emoji.owner_user_id,
        to_group_id=emoji.owner_group_id,
        performed_by_user_id=user_id,
    )

    await session.commit()
    await session.refresh(emoji)
    return emoji


async def delete_emoji(
    session: AsyncSession,
    emoji_id: int,
    user_id: int,
) -> bool:
    """
    Soft-delete a custom emoji.

    Only the owner can delete. Returns True on success, False otherwise.
    """
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None or not emoji.custom:
        return False

    if not await _is_emoji_owner(session, emoji, user_id):
        return False

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji_id,
        action="deleted",
        from_user_id=emoji.owner_user_id,
        from_group_id=emoji.owner_group_id,
        performed_by_user_id=user_id,
    )

    emoji.deleted = True
    emoji.enabled = False
    await session.commit()
    return True


async def transfer_emoji_ownership(
    session: AsyncSession,
    emoji_id: int,
    current_user_id: int,
    new_owner_user_id: Optional[int] = None,
    new_owner_group_id: Optional[int] = None,
) -> Optional[Emoji]:
    """
    Transfer ownership of a custom emoji to another user or group.

    Only the current owner can transfer. Returns None if not found/owned.
    Records the transfer in the ownership ledger.
    """
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None or not emoji.custom:
        return None

    if not await _is_emoji_owner(session, emoji, current_user_id):
        return None

    old_user_id = emoji.owner_user_id
    old_group_id = emoji.owner_group_id
    emoji.owner_user_id = new_owner_user_id
    emoji.owner_group_id = new_owner_group_id

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji_id,
        action="transferred",
        from_user_id=old_user_id,
        from_group_id=old_group_id,
        to_user_id=new_owner_user_id,
        to_group_id=new_owner_group_id,
        performed_by_user_id=current_user_id,
    )

    await session.commit()
    await session.refresh(emoji)
    return emoji


async def _is_emoji_owner(
    session: AsyncSession,
    emoji: Emoji,
    user_id: int,
) -> bool:
    """Check if user owns an emoji (directly or through group admin status)."""
    # Direct ownership
    if emoji.owner_user_id == user_id:
        return True

    # Group ownership - check if user is a group admin
    if emoji.owner_group_id is not None:
        from txwtf.core import _is_user_in_group, _is_user_group_admin

        try:
            in_group = await _is_user_in_group(session, emoji.owner_group_id, user_id)
            if in_group:
                is_admin = await _is_user_group_admin(
                    session, emoji.owner_group_id, user_id
                )
                return is_admin
        except Exception:
            pass

    return False


# ---------------------------------------------------------------------------
# Ownership Ledger
# ---------------------------------------------------------------------------


async def record_ownership_event(
    session: AsyncSession,
    entity_type: str,
    entity_id: int,
    action: str,
    performed_by_user_id: int,
    from_user_id: Optional[int] = None,
    from_group_id: Optional[int] = None,
    to_user_id: Optional[int] = None,
    to_group_id: Optional[int] = None,
    note: Optional[str] = None,
) -> "OwnershipLedger":
    """Record an ownership change event in the ledger."""
    from txwtf.core.model import OwnershipLedger

    entry = OwnershipLedger(
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        from_user_id=from_user_id,
        from_group_id=from_group_id,
        to_user_id=to_user_id,
        to_group_id=to_group_id,
        performed_by_user_id=performed_by_user_id,
        note=note,
    )
    session.add(entry)
    return entry


async def get_ownership_history(
    session: AsyncSession,
    entity_type: str,
    entity_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List["OwnershipLedger"], int]:
    """Get the ownership history for an emoji or tag."""
    from txwtf.core.model import OwnershipLedger

    count_stmt = select(func.count()).where(
        OwnershipLedger.entity_type == entity_type,
        OwnershipLedger.entity_id == entity_id,
    )
    total = (await session.exec(count_stmt)).one()

    stmt = (
        select(OwnershipLedger)
        .where(
            OwnershipLedger.entity_type == entity_type,
            OwnershipLedger.entity_id == entity_id,
        )
        .order_by(OwnershipLedger.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.exec(stmt)
    entries = list(result.all())
    return entries, total


# ---------------------------------------------------------------------------
# Emoji detail + admin operations
# ---------------------------------------------------------------------------


async def get_emoji_detail(
    session: AsyncSession,
    emoji_id: int,
) -> Optional[Emoji]:
    """Get a single emoji by ID (including deleted, for admin viewing)."""
    stmt = select(Emoji).where(Emoji.id == emoji_id)
    result = await session.exec(stmt)
    return result.first()


async def list_all_emojis(
    session: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    search: Optional[str] = None,
    include_disabled: bool = False,
    include_standard: bool = False,
) -> Tuple[List[Emoji], int]:
    """List emojis for the directory. By default shows enabled custom emojis."""
    conditions = [Emoji.deleted == False]  # noqa: E712

    if not include_disabled:
        conditions.append(Emoji.enabled == True)  # noqa: E712

    if not include_standard:
        conditions.append(Emoji.custom == True)  # noqa: E712

    if search:
        conditions.append(Emoji.name.ilike(f"%{search}%"))

    count_stmt = select(func.count()).where(*conditions).select_from(Emoji)
    total = (await session.exec(count_stmt)).one()

    stmt = (
        select(Emoji)
        .where(*conditions)
        .order_by(Emoji.name.asc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.exec(stmt)
    emojis = list(result.all())
    return emojis, total


async def admin_update_emoji(
    session: AsyncSession,
    emoji_id: int,
    admin_user_id: int,
    image_url: Optional[str] = None,
    unicode_char: Optional[str] = None,
    description: Optional[str] = None,
    pinned_post_id: Optional[int] = ...,
) -> Optional[Emoji]:
    """Admin: update any emoji regardless of ownership."""
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None:
        return None

    if image_url is not None and not emoji_images.is_unchanged_image_url(
        emoji, image_url
    ):
        if not image_url.startswith(("http://", "https://")):
            raise ValueError("image_url must be http or https")
        emoji_images.set_image_source(emoji, image_url)

    if unicode_char is not None:
        emoji.unicode = unicode_char

    if description is not None:
        emoji.description = description

    if pinned_post_id is not ...:
        emoji.pinned_post_id = pinned_post_id

    # Ensure at least one source remains
    if not emoji.url and not emoji.unicode:
        raise ValueError("Emoji must have either an image URL or a unicode character")

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji_id,
        action="admin_edited",
        performed_by_user_id=admin_user_id,
        from_user_id=emoji.owner_user_id,
        from_group_id=emoji.owner_group_id,
        to_user_id=emoji.owner_user_id,
        to_group_id=emoji.owner_group_id,
        note="Admin edit",
    )

    await session.commit()
    await session.refresh(emoji)
    return emoji


async def admin_delete_emoji(
    session: AsyncSession,
    emoji_id: int,
    admin_user_id: int,
) -> bool:
    """Admin: soft-delete any emoji regardless of ownership."""
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None or not emoji.custom:
        return False

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji_id,
        action="admin_deleted",
        performed_by_user_id=admin_user_id,
        from_user_id=emoji.owner_user_id,
        from_group_id=emoji.owner_group_id,
    )

    emoji.deleted = True
    emoji.enabled = False
    await session.commit()
    return True


async def admin_transfer_emoji(
    session: AsyncSession,
    emoji_id: int,
    admin_user_id: int,
    new_owner_user_id: Optional[int] = None,
    new_owner_group_id: Optional[int] = None,
) -> Optional[Emoji]:
    """Admin: transfer any emoji regardless of current ownership."""
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None or not emoji.custom:
        return None

    old_user_id = emoji.owner_user_id
    old_group_id = emoji.owner_group_id
    emoji.owner_user_id = new_owner_user_id
    emoji.owner_group_id = new_owner_group_id

    await record_ownership_event(
        session,
        entity_type="emoji",
        entity_id=emoji_id,
        action="admin_transferred",
        from_user_id=old_user_id,
        from_group_id=old_group_id,
        to_user_id=new_owner_user_id,
        to_group_id=new_owner_group_id,
        performed_by_user_id=admin_user_id,
    )

    await session.commit()
    await session.refresh(emoji)
    return emoji


async def update_emoji_pinned_post(
    session: AsyncSession,
    emoji_id: int,
    user_id: int,
    pinned_post_id: Optional[int],
) -> Optional[Emoji]:
    """Set or clear the pinned example post for an emoji. Owner or admin only."""
    emoji = await get_emoji_by_id(session, emoji_id)
    if emoji is None:
        return None

    if not await _is_emoji_owner(session, emoji, user_id):
        return None

    emoji.pinned_post_id = pinned_post_id
    await session.commit()
    await session.refresh(emoji)
    return emoji


# ---------------------------------------------------------------------------
# Tag admin operations
# ---------------------------------------------------------------------------


async def admin_update_tag(
    session: AsyncSession,
    tag_id: int,
    admin_user_id: int,
    description: Optional[str] = None,
    pinned_post_id: Optional[int] = ...,
) -> Optional[Tag]:
    """Admin: update any tag regardless of ownership."""
    tag = await get_tag_by_id(session, tag_id)
    if tag is None:
        return None

    if description is not None:
        # Hashtag descriptions are Quill HTML rendered with innerHTML by the
        # SPA; strip anything outside the rich-text allow-list before storing.
        tag.description = sanitize_html(description)

    if pinned_post_id is not ...:
        if pinned_post_id is not None:
            # Verify post has this tag
            post_tag_stmt = select(PostTag).where(
                PostTag.tag_id == tag_id,
                PostTag.post_id == pinned_post_id,
            )
            result = await session.exec(post_tag_stmt)
            if not result.first():
                return tag  # Silently skip invalid pin
        tag.pinned_post_id = pinned_post_id

    await record_ownership_event(
        session,
        entity_type="tag",
        entity_id=tag_id,
        action="admin_edited",
        performed_by_user_id=admin_user_id,
        from_user_id=tag.owner_user_id,
        from_group_id=tag.owner_group_id,
        to_user_id=tag.owner_user_id,
        to_group_id=tag.owner_group_id,
        note="Admin edit",
    )

    await session.commit()
    await session.refresh(tag)
    return tag


async def admin_transfer_tag(
    session: AsyncSession,
    tag_id: int,
    admin_user_id: int,
    new_owner_user_id: Optional[int] = None,
    new_owner_group_id: Optional[int] = None,
) -> Optional[Tag]:
    """Admin: transfer any tag regardless of current ownership."""
    tag = await get_tag_by_id(session, tag_id)
    if tag is None:
        return None

    old_user_id = tag.owner_user_id
    old_group_id = tag.owner_group_id
    tag.owner_user_id = new_owner_user_id
    tag.owner_group_id = new_owner_group_id

    await record_ownership_event(
        session,
        entity_type="tag",
        entity_id=tag_id,
        action="admin_transferred",
        from_user_id=old_user_id,
        from_group_id=old_group_id,
        to_user_id=new_owner_user_id,
        to_group_id=new_owner_group_id,
        performed_by_user_id=admin_user_id,
    )

    await session.commit()
    await session.refresh(tag)
    return tag


_STANDARD_EMOJI_CACHE: Optional[Dict[str, str]] = None


def _standard_emoji_data_path() -> str:
    """Absolute path to the bundled Slack standard-emoji dataset."""
    return os.path.join(os.path.dirname(__file__), "data", "slack_emoji.json")


def load_standard_emoji() -> Dict[str, str]:
    """Load and cache the ``{short_name: unicode_char}`` standard emoji map.

    The dataset is keyed by the Slack-style shortcodes (from iamcal/emoji-data)
    so authors can type ``:chart_with_upwards_trend:`` and have it render as the
    native glyph. Returns an empty dict if the dataset is unavailable.
    """
    global _STANDARD_EMOJI_CACHE
    if _STANDARD_EMOJI_CACHE is not None:
        return _STANDARD_EMOJI_CACHE
    path = _standard_emoji_data_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError) as exc:  # pragma: no cover - defensive
        logger.warning("Could not load standard emoji dataset: %s", exc)
        data = {}
    _STANDARD_EMOJI_CACHE = {_normalize_emoji_name(k): v for k, v in data.items() if v}
    return _STANDARD_EMOJI_CACHE


async def seed_standard_emojis(session: AsyncSession) -> Dict[str, int]:
    """Idempotently seed the standard (unicode) emoji set.

    - Inserts any standard shortcode that has no existing :class:`Emoji` row as a
      non-custom unicode emoji.
    - Backfills the ``unicode`` field on pre-existing rows that have neither a
      ``unicode`` glyph nor an image ``url`` (e.g. reaction emojis lazily created
      by name), so ``:heart:`` renders as a glyph.
    - Never touches custom/image emojis or rows that already have a glyph.

    Returns counts ``{"created": n, "backfilled": m}``.
    """
    standard = load_standard_emoji()
    if not standard:
        return {"created": 0, "backfilled": 0}

    # Fetch all existing emoji rows once (the table is small).
    existing_rows = (await session.exec(select(Emoji))).all()
    by_name: Dict[str, Emoji] = {row.name: row for row in existing_rows}

    new_rows: List[Dict[str, Any]] = []
    backfilled = 0
    for name, char in standard.items():
        if not name or not char:
            continue
        row = by_name.get(name)
        if row is None:
            new_rows.append(
                dict(
                    name=name, shortcode=name, unicode=char, enabled=True, custom=False
                )
            )
        elif not row.unicode and not row.url and not row.deleted:
            # Backfill a glyph onto a row that has neither image nor unicode.
            row.unicode = char
            session.add(row)
            backfilled += 1

    if new_rows:
        # One executemany INSERT, not ~2,000 Emoji objects pushed through the
        # unit of work: the same rows (ids, column and server defaults
        # included) in ~0.1s instead of ~5s. A fresh database pays this on
        # every startup, and the test suite starts hundreds of apps on fresh
        # databases.
        await session.exec(insert(Emoji), params=new_rows)
    if new_rows or backfilled:
        await session.commit()
    return {"created": len(new_rows), "backfilled": backfilled}


async def import_slack_emojis(
    session: AsyncSession,
    user_id: int,
    emoji_map: Dict[str, str],
) -> Dict[str, Any]:
    """Import custom emojis from a Slack ``emoji.json`` export.

    ``emoji_map`` is Slack's ``{name: value}`` mapping where ``value`` is either
    an image URL (``https://emoji.slack-edge.com/...``) or an ``alias:other``
    reference to another emoji. Image emojis are created as custom emojis owned
    by ``user_id``; aliases get the same image as their target when that target
    is known. Existing names are skipped.

    Each image is downloaded and stored in this instance's storage
    (:mod:`txwtf.core.emoji_images`), so the emoji is served from here, never
    from Slack. An emoji whose image can't be downloaded or stored is not
    created and is reported in ``errors``. At most
    :data:`~txwtf.core.emoji_images.MAX_IMPORT_IMAGES` emojis are created per
    call; importing the same export again carries on with the rest.

    Returns ``{"created": [...], "skipped": [...], "errors": [...]}``.
    """
    if not isinstance(emoji_map, dict):
        raise ValueError("Slack emoji data must be an object of name -> value.")

    created: List[str] = []
    skipped: List[str] = []
    errors: List[Dict[str, str]] = []

    # Resolve alias chains up front against the provided map.
    def resolve_url(name: str, _seen: Optional[Set[str]] = None) -> Optional[str]:
        if _seen is None:
            _seen = set()
        if name in _seen:
            return None
        _seen.add(name)
        value = emoji_map.get(name)
        if not value or not isinstance(value, str):
            return None
        if value.startswith("alias:"):
            return resolve_url(value.split(":", 1)[1], _seen)
        if value.startswith("http://") or value.startswith("https://"):
            return value
        return None

    # (name, source URL) for every emoji to create, in the export's order.
    wanted: List[Tuple[str, str]] = []
    wanted_names: Set[str] = set()
    for raw_name, value in emoji_map.items():
        name = _normalize_emoji_name(raw_name)
        if not name or not EMOJI_NAME_PATTERN.match(name):
            errors.append({"name": str(raw_name), "error": "invalid name"})
            continue
        image_url = resolve_url(raw_name)
        if not image_url:
            errors.append({"name": name, "error": "no image url"})
            continue
        if name in wanted_names:
            # Two export names that normalize to one (``Foo`` and ``foo``).
            skipped.append(name)
            continue
        existing = await get_emoji_by_name(session, name)
        if existing is not None:
            skipped.append(name)
            continue
        if len(wanted) >= emoji_images.MAX_IMPORT_IMAGES:
            errors.append(
                {
                    "name": name,
                    "error": "import limit reached; import the file again "
                    "for the rest",
                }
            )
            continue
        wanted.append((name, image_url))
        wanted_names.add(name)

    fetched = await emoji_images.fetch_emoji_images(url for _, url in wanted)
    # Aliases share their target's URL: store each image once.
    stored_by_url: Dict[str, Any] = {}
    new_emojis: List[Emoji] = []
    now = datetime.now(timezone.utc)
    for name, image_url in wanted:
        image = fetched[image_url]
        if isinstance(image, emoji_images.EmojiImageError):
            errors.append({"name": name, "error": str(image)})
            continue
        if image_url not in stored_by_url:
            try:
                stored_by_url[image_url] = await emoji_images.store_emoji_image(
                    image, name, user_id
                )
            except emoji_images.EmojiImageError as exc:
                stored_by_url[image_url] = exc
        stored = stored_by_url[image_url]
        if isinstance(stored, emoji_images.EmojiImageError):
            errors.append({"name": name, "error": str(stored)})
            continue
        emoji = Emoji(
            name=name,
            shortcode=name,
            source_url=image_url,
            image_storage_key=stored.storage_key,
            image_mime_type=image.mime_type,
            image_sha256=stored.checksum,
            image_fetch_attempted_at=now,
            description="Imported from Slack",
            added_by_user_id=user_id,
            enabled=True,
            custom=True,
            owner_user_id=user_id,
        )
        session.add(emoji)
        new_emojis.append(emoji)
        created.append(name)

    if new_emojis:
        # ``url`` names this instance's copy, which needs the row's id.
        await session.flush()
        for emoji in new_emojis:
            emoji.url = emoji_images.emoji_image_path(emoji.id)
        await session.commit()
    return {"created": created, "skipped": skipped, "errors": errors}


async def build_emoji_mapping(
    session: AsyncSession,
    content: str,
) -> Dict[str, str]:
    """
    Build a name->HTML mapping for the custom emoji shortcodes in ``content``.

    Only enabled, non-deleted custom emojis are included. Names not matching a
    known emoji are simply omitted (their ``:name:`` is left as-is on render).
    """
    names = parse_emoji_names(content)
    if not names:
        return {}

    lowered = [n.lower() for n in names]
    statement = select(Emoji).where(
        Emoji.deleted == False,
        Emoji.enabled == True,
        Emoji.name.in_(lowered),
    )
    result = await session.exec(statement)
    mapping: Dict[str, str] = {}
    for emoji in result.all():
        rendered = render_emoji_html(
            emoji.name, emoji.url, emoji.unicode, emoji_id=emoji.id
        )
        # Map both the canonical (lowercase) name and any original-cased
        # occurrences so ``:NAME:`` and ``:name:`` both resolve.
        mapping[emoji.name] = rendered
    # Allow case-insensitive matches by mapping the as-typed names too.
    for original in names:
        if original.lower() in mapping and original not in mapping:
            mapping[original] = mapping[original.lower()]
    return mapping


# =============================================================================
# Direct Message Operations
# =============================================================================


async def get_or_create_conversation(
    session: AsyncSession,
    user_id: int,
    other_user_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> Conversation:
    """
    Get or create a 1:1 conversation between two users.
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationCreateAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationCreate
        )

    # Normalize participant order for consistent lookup
    p1, p2 = sorted([user_id, other_user_id])

    # Try to find existing conversation
    statement = select(Conversation).where(
        Conversation.is_group == False,
        Conversation.participant_1_id == p1,
        Conversation.participant_2_id == p2,
    )
    result = await session.exec(statement)
    conv = result.first()

    if conv:
        # An existing conversation stays readable even after a block; sending
        # in it is what send_direct_message refuses.
        return conv

    if not await may_start_conversation(session, user_id, other_user_id):
        raise _conversation_refused()

    # Create new conversation
    conv = Conversation(
        is_group=False,
        participant_1_id=p1,
        participant_2_id=p2,
        creator_id=user_id,
    )
    session.add(conv)
    await session.flush()

    # Add participants
    for uid in [p1, p2]:
        participant = ConversationParticipant(
            conversation_id=conv.id,
            user_id=uid,
        )
        session.add(participant)

    await session.commit()
    await session.refresh(conv)

    logger.info(f"Created conversation {conv.id} between users {p1} and {p2}")

    if emit_event:
        await _emit_dm_event(conv, None, EventType.DM_CONVERSATION_CREATED)

    return conv


async def create_group_conversation(
    session: AsyncSession,
    creator_id: int,
    participant_ids: List[int],
    name: Optional[str] = None,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> Conversation:
    """
    Create a group DM conversation.
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = creator_id

    if acting_user_id == creator_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationCreateAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationCreate
        )

    # A guest can be added to a group DM, but can't create one
    # (CALLS_AND_GUESTS.md section 2).
    creator = await session.get(User, creator_id)
    if creator is not None and creator.is_guest:
        raise SocialError(
            ErrorCode.GuestNotAllowed, "Guests can't create group conversations"
        )

    # Someone who has blocked the creator isn't added.
    blockers = await _blockers_of(session, creator_id, participant_ids)
    participant_ids = [u for u in participant_ids if u not in blockers]

    if creator_id not in participant_ids:
        participant_ids.append(creator_id)

    if len(participant_ids) < 2:
        raise SocialError(
            ErrorCode.InvalidInput, "Group conversation needs at least 2 participants"
        )

    conv = Conversation(
        name=name,
        is_group=True,
        creator_id=creator_id,
    )
    session.add(conv)
    await session.flush()

    # Add participants. The creator becomes the group "owner"; everyone else is
    # a "member" invited by the creator (POST_TYPES feature 14).
    for uid in participant_ids:
        participant = ConversationParticipant(
            conversation_id=conv.id,
            user_id=uid,
            role="owner" if uid == creator_id else "member",
            invited_by_id=None if uid == creator_id else creator_id,
        )
        session.add(participant)

    await session.commit()
    await session.refresh(conv)

    logger.info(
        f"Created group conversation {conv.id} with {len(participant_ids)} participants"
    )

    if emit_event:
        await _emit_dm_event(conv, None, EventType.DM_CONVERSATION_CREATED)

    return conv


async def send_direct_message(
    session: AsyncSession,
    conversation_id: int,
    sender_id: int,
    content: str,
    attachment_ids: Optional[List[int]] = None,
    price_scrip: Optional[Decimal] = None,
    expires_in: Optional[int] = None,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> DirectMessage:
    """
    Send a direct message in a conversation.

    If ``price_scrip`` is a positive value the message is created as paid/locked
    content: recipients see a placeholder until they pay to unlock it via
    :func:`unlock_dm`.

    If ``expires_in`` (seconds) is provided, or the conversation has a
    ``default_message_ttl``, the message becomes ephemeral and is hard-deleted
    by the background expiration job once ``expires_at`` passes. An explicit
    ``expires_in`` overrides the conversation default.
    """
    authorize_database_session = _get_authorize_database_session()

    # Permission check
    if acting_user_id is None:
        acting_user_id = sender_id

    if acting_user_id == sender_id:
        await authorize_database_session(session, PermissionCode.SocialDMSendAsUser)
    else:
        await authorize_database_session(session, PermissionCode.SocialDMSend)

    # Verify sender is a participant
    part_stmt = select(ConversationParticipant).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id == sender_id,
        ConversationParticipant.left_at == None,
    )
    part_result = await session.exec(part_stmt)
    participant = part_result.first()

    if participant is None:
        raise SocialError(
            ErrorCode.ConversationAccessDenied, "Not a participant in this conversation"
        )

    # In a 1:1 conversation, someone the other side has blocked can read but
    # not send (CALLS_AND_GUESTS.md section 2).
    if await blocked_in_conversation(session, conversation_id, sender_id):
        raise _conversation_refused()

    # An end-to-end encrypted conversation takes no plaintext: its members'
    # clients read only the encrypted channel, so it would sit readable on the
    # server and go unseen (docs/ENCRYPTED_MESSAGING.md). Group system
    # messages don't come through here and stay as they are.
    encrypted = (
        await session.exec(
            select(Conversation.is_encrypted).where(Conversation.id == conversation_id)
        )
    ).first()
    if encrypted:
        sender = await session.get(User, sender_id)
        raise SocialError(
            ErrorCode.E2EEConversationEncrypted,
            (
                "Guests can't send in an end-to-end encrypted conversation"
                if sender is not None and sender.is_guest
                else "This conversation is end-to-end encrypted: send the message "
                "encrypted"
            ),
        )

    # Validate content
    if not content or not content.strip():
        raise SocialError(ErrorCode.InvalidInput, "Message content cannot be empty")

    attachment_ids = await _check_attachment_ids(
        session, attachment_ids, sender_id, conversation_id=conversation_id
    )

    # Validate paid-content price
    is_paid_content = False
    price_value: Optional[Decimal] = None
    if price_scrip is not None:
        # A guest has no wallet, so it sells nothing (CALLS_AND_GUESTS.md).
        sender = await session.get(User, sender_id)
        if sender is not None and sender.is_guest:
            raise SocialError(
                ErrorCode.GuestNotAllowed, "Guests can't send paid messages"
            )
        price_value = Decimal(str(price_scrip))
        if price_value <= 0:
            raise DMUnlockInvalidPriceError(price_value)
        is_paid_content = True

    # Load the conversation up front so we can apply its disappearing-message
    # default TTL and update its last-activity timestamp below.
    conv_stmt = select(Conversation).where(Conversation.id == conversation_id)
    conv_result = await session.exec(conv_stmt)
    conv = conv_result.first()

    # Resolve disappearing-message expiry. An explicit ``expires_in`` overrides
    # the conversation default TTL.
    expires_at: Optional[datetime] = None
    is_ephemeral = False
    ttl_seconds: Optional[int] = None
    if expires_in is not None:
        if not isinstance(expires_in, int) or expires_in <= 0:
            raise SocialError(
                ErrorCode.InvalidInput, "expires_in must be a positive integer"
            )
        ttl_seconds = expires_in
    elif conv is not None and conv.default_message_ttl:
        ttl_seconds = conv.default_message_ttl
    if ttl_seconds:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
        is_ephemeral = True

    # Create message
    emoji_mapping = await build_emoji_mapping(session, content)
    content_html = render_content_html(content, emoji_mapping=emoji_mapping)

    message = DirectMessage(
        conversation_id=conversation_id,
        sender_id=sender_id,
        content=content,
        content_html=content_html,
        is_paid_content=is_paid_content,
        price_scrip=price_value,
        expires_at=expires_at,
        is_ephemeral=is_ephemeral,
    )
    session.add(message)
    try:
        await session.flush()
    except DBAPIError as exc:
        if "StringDataRightTruncation" in str(type(exc.orig).__name__):
            raise SocialError(
                ErrorCode.InvalidInput,
                "Message content too long after rendering",
            )
        raise

    # Add attachments
    if attachment_ids:
        for order, file_id in enumerate(attachment_ids):
            attachment = DMAttachment(
                direct_message_id=message.id,
                user_file_id=file_id,
                display_order=order,
            )
            session.add(attachment)

    # Update conversation last_message_at (conv was loaded above)
    if conv:
        conv.last_message_at = datetime.now(timezone.utc)

    # Update unread counts for other participants and create notifications
    update_stmt = select(ConversationParticipant).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id != sender_id,
        ConversationParticipant.left_at == None,
    )
    update_result = await session.exec(update_stmt)
    recipient_user_ids = []
    for part in update_result:
        part.unread_count += 1
        recipient_user_ids.append(part.user_id)

    await session.commit()
    await session.refresh(message)

    # Get sender info for notifications
    sender_stmt = select(User).where(User.id == sender_id)
    sender_result = await session.exec(sender_stmt)
    sender = sender_result.first()
    sender_username = sender.username if sender else "Unknown"

    # Create notifications for recipients. Each notification is
    # created in a dedicated SAVEPOINT so a failure on one recipient
    # (e.g. a transient enum / FK problem) does not poison the outer
    # transaction and reject the outer commit below.
    from txwtf.core.notification import notify_direct_message

    notif_preview = (
        "🔒 Locked message" if is_paid_content else (content[:50] if content else "")
    )
    for recipient_id in recipient_user_ids:
        try:
            async with session.begin_nested():
                await notify_direct_message(
                    session=session,
                    user_id=recipient_id,
                    sender_id=sender_id,
                    sender_username=sender_username,
                    conversation_id=conversation_id,
                    message_preview=notif_preview,
                )
        except Exception as e:
            logger.warning(
                f"Failed to create DM notification for user {recipient_id}: {e}"
            )

    await session.commit()

    logger.info(f"Sent DM {message.id} in conversation {conversation_id}")

    if emit_event:
        await _emit_dm_event(conv, message, EventType.DM_MESSAGE_SENT)

    return message


async def get_conversations(
    session: AsyncSession,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Conversation], int]:
    """
    Get user's conversations sorted by last activity.
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.SocialDMReadAsUser)

    # Get conversation IDs for this user
    participant_stmt = select(ConversationParticipant.conversation_id).where(
        ConversationParticipant.user_id == user_id,
        ConversationParticipant.left_at == None,
    )

    # Count
    count_stmt = select(func.count()).select_from(participant_stmt.subquery())
    count_result = await session.exec(count_stmt)
    total = count_result.one()

    # Get conversations
    statement = (
        select(Conversation)
        .join(
            ConversationParticipant,
            Conversation.id == ConversationParticipant.conversation_id,
        )
        .where(
            ConversationParticipant.user_id == user_id,
            ConversationParticipant.left_at == None,
        )
        .order_by(
            Conversation.last_message_at.is_(None),
            Conversation.last_message_at.desc(),
        )
        .offset(offset)
        .limit(limit)
    )

    result = await session.exec(statement)
    conversations = list(result.all())

    return conversations, total


async def get_own_read_states(
    session: AsyncSession,
    user_id: int,
    conversation_ids: List[int],
) -> Dict[int, Tuple[int, Optional[datetime]]]:
    """
    The caller's own read state in each of ``conversation_ids``: its unread
    count and when it last read the conversation (``POST .../read``), from its
    own participant row only, never another member's. A conversation the user
    isn't in (or has left) is absent.
    """
    if not conversation_ids:
        return {}
    result = await session.exec(
        select(
            ConversationParticipant.conversation_id,
            ConversationParticipant.unread_count,
            ConversationParticipant.last_read_at,
        ).where(
            ConversationParticipant.user_id == user_id,
            col(ConversationParticipant.conversation_id).in_(conversation_ids),
            ConversationParticipant.left_at == None,  # noqa: E711
        )
    )
    return {cid: (count or 0, read_at) for cid, count, read_at in result.all()}


async def get_conversation_messages(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
) -> List[DirectMessage]:
    """
    Get messages in a conversation.
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.SocialDMReadAsUser)

    # Verify user is participant
    part_stmt = select(ConversationParticipant).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id == user_id,
    )
    part_result = await session.exec(part_stmt)
    if part_result.first() is None:
        raise SocialError(ErrorCode.ConversationAccessDenied, "Not a participant")

    # Get messages. Already-expired disappearing messages are hidden
    # immediately (POST_TYPES feature 12) even before the background job
    # hard-deletes them, so they never linger in the conversation view.
    now = datetime.now(timezone.utc)
    statement = select(DirectMessage).where(
        DirectMessage.conversation_id == conversation_id,
        DirectMessage.deleted == False,
        or_(
            DirectMessage.expires_at == None,  # noqa: E711
            DirectMessage.expires_at > now,
        ),
    )

    if before_id:
        statement = statement.where(DirectMessage.id < before_id)

    statement = statement.order_by(DirectMessage.created_at.desc()).limit(limit)

    result = await session.exec(statement)
    messages = list(result.all())

    # Return in chronological order
    return list(reversed(messages))


async def mark_conversation_read(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    emit_event: bool = True,
) -> None:
    """
    Mark a conversation as read.
    """
    part_stmt = select(ConversationParticipant).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id == user_id,
    )
    part_result = await session.exec(part_stmt)
    participant = part_result.first()

    if participant:
        participant.last_read_at = datetime.now(timezone.utc)
        participant.unread_count = 0
        await session.commit()

        if emit_event:
            conv_stmt = select(Conversation).where(Conversation.id == conversation_id)
            conv_result = await session.exec(conv_stmt)
            conv = conv_result.first()
            if conv:
                await _emit_dm_event(conv, None, EventType.DM_MESSAGE_READ, user_id)


# =============================================================================
# Paid/Locked Direct Messages (POST_TYPES feature 11)
# =============================================================================


async def get_dm_internal(
    session: AsyncSession, message_id: int
) -> Optional[DirectMessage]:
    """Load a (non-deleted) DirectMessage by id, or None."""
    stmt = select(DirectMessage).where(
        DirectMessage.id == message_id,
        DirectMessage.deleted == False,  # noqa: E712
    )
    result = await session.exec(stmt)
    return result.first()


async def user_has_unlocked_dm(
    session: AsyncSession,
    user_id: int,
    message_id: int,
) -> bool:
    """Return True if the user has a DMUnlock record for the message."""
    stmt = select(DMUnlock).where(
        DMUnlock.user_id == user_id,
        DMUnlock.direct_message_id == message_id,
    )
    result = await session.exec(stmt)
    return result.first() is not None


async def get_unlocked_dm_ids(
    session: AsyncSession,
    user_id: int,
    message_ids: List[int],
) -> set:
    """Return the subset of ``message_ids`` the user has unlocked."""
    if not message_ids:
        return set()
    stmt = select(DMUnlock.direct_message_id).where(
        DMUnlock.user_id == user_id,
        DMUnlock.direct_message_id.in_(message_ids),
    )
    result = await session.exec(stmt)
    return set(result.all())


def dm_is_locked_for(
    message: DirectMessage, viewer_user_id: int, unlocked: bool
) -> bool:
    """Return True if a paid message should be masked for the given viewer.

    The sender always sees their own message; anyone who has unlocked it sees
    it; everyone else sees a locked placeholder.
    """
    if not message.is_paid_content:
        return False
    if message.sender_id == viewer_user_id:
        return False
    return not unlocked


async def _verify_dm_participant(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
) -> None:
    """Raise ConversationAccessDenied if the user is not an active participant."""
    part_stmt = select(ConversationParticipant).where(
        ConversationParticipant.conversation_id == conversation_id,
        ConversationParticipant.user_id == user_id,
        ConversationParticipant.left_at == None,  # noqa: E711
    )
    part_result = await session.exec(part_stmt)
    if part_result.first() is None:
        raise SocialError(ErrorCode.ConversationAccessDenied, "Not a participant")


async def unlock_dm(
    session: AsyncSession,
    user_id: int,
    message_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> DMUnlock:
    """
    Pay to unlock a paid/locked direct message.

    The message's ``price_scrip`` is debited from the buyer. A platform fee
    (per the ``platform_dm_unlock_fee_percent`` monetization setting) is routed
    to the ``__treasury__`` account and the net amount is transferred to the
    message's sender. A :class:`DMUnlock` record is created and the message's
    denormalized unlock counters are updated.

    Raises:
        DMMessageNotFoundError: message does not exist / is deleted
        DMUnlockNotPaidError: message is not paid content
        DMUnlockSelfUnlockError: unlocking your own message
        DMUnlockAlreadyUnlockedError: user already unlocked this message
        DMUnlockInsufficientBalanceError: buyer lacks sufficient scrip
    """
    from txwtf.core.scrip import (
        SCRIP_SYMBOL,
        ensure_scrip_currency,
        ensure_treasury_account,
        get_platform_fee_percent,
        platform_fee_amount,
        get_scrip_balance,
        _treasury_account_id,
        _user_scrip_account_id,
    )
    from txwtf.core.bank import Bank

    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialDMUnlockCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialDMUnlockCreate)

    message = await get_dm_internal(session, message_id)
    if message is None:
        raise DMMessageNotFoundError(message_id)

    # Buyer must be a participant in the conversation.
    await _verify_dm_participant(session, message.conversation_id, user_id)

    if (
        not message.is_paid_content
        or message.price_scrip is None
        or message.price_scrip <= 0
    ):
        raise DMUnlockNotPaidError(message_id)

    if message.sender_id == user_id:
        raise DMUnlockSelfUnlockError(message_id)

    existing_stmt = select(DMUnlock).where(
        DMUnlock.user_id == user_id,
        DMUnlock.direct_message_id == message_id,
    )
    existing_result = await session.exec(existing_stmt)
    if existing_result.first() is not None:
        raise DMUnlockAlreadyUnlockedError(message_id)

    price = Decimal(str(message.price_scrip))

    await ensure_scrip_currency(session)
    await ensure_treasury_account(session)

    balance = await get_scrip_balance(session, user_id)
    if balance < price:
        raise DMUnlockInsufficientBalanceError(message_id)

    fee_percent = await get_platform_fee_percent(session, "dm_unlock")
    fee_amount = platform_fee_amount(price, fee_percent)
    if fee_amount < 0:
        fee_amount = Decimal("0")
    if fee_amount > price:
        fee_amount = price
    net_amount = price - fee_amount

    bank = Bank(session)
    buyer_acct = await _user_scrip_account_id(session, user_id)
    sender_acct = await _user_scrip_account_id(session, message.sender_id)

    if fee_amount > 0:
        treasury_acct = await _treasury_account_id(session)
        await bank.transfer(buyer_acct, treasury_acct, fee_amount, SCRIP_SYMBOL)
    if net_amount > 0:
        await bank.transfer(buyer_acct, sender_acct, net_amount, SCRIP_SYMBOL)

    unlock = DMUnlock(
        user_id=user_id,
        direct_message_id=message_id,
        amount_paid=price,
        fee_amount=fee_amount,
        net_amount=net_amount,
    )
    session.add(unlock)

    from sqlalchemy import update

    stmt = (
        update(DirectMessage)
        .where(DirectMessage.id == message_id)
        .values(
            unlock_count=DirectMessage.unlock_count + 1,
            revenue_scrip=DirectMessage.revenue_scrip + net_amount,
        )
    )
    await session.exec(stmt)

    create_notification = _get_create_notification()
    try:
        buyer = await _get_user_brief(session, user_id)
        buyer_name = (
            buyer.get("username", f"user{user_id}") if buyer else f"user{user_id}"
        )
        await create_notification(
            session,
            message.sender_id,
            NotificationType.DM_UNLOCKED,
            f"🔓 @{buyer_name} unlocked your message for {price} scrip",
            related_id=message.conversation_id,
            related_type="conversation",
            extra_data={
                "message_id": message_id,
                "conversation_id": message.conversation_id,
                "buyer_id": user_id,
                "amount": str(price),
                "net_amount": str(net_amount),
            },
        )
    except Exception as exc:  # notification failures must not void the unlock
        logger.warning("dm unlock notification failed for msg %s: %s", message_id, exc)

    await session.commit()
    await session.refresh(unlock)
    await session.refresh(message)

    logger.info(
        "User %s unlocked DM %s for %s scrip (fee %s)",
        user_id,
        message_id,
        price,
        fee_amount,
    )

    if emit_event:
        conv_stmt = select(Conversation).where(
            Conversation.id == message.conversation_id
        )
        conv = (await session.exec(conv_stmt)).first()
        if conv:
            await _emit_dm_event(conv, message, EventType.DM_MESSAGE_UNLOCKED)

    return unlock


# =============================================================================
# Disappearing Direct Messages (POST_TYPES feature 12)
# =============================================================================


async def update_conversation_settings(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    default_message_ttl: Optional[int] = None,
    acting_user_id: Optional[int] = None,
) -> Conversation:
    """
    Update conversation-level settings. Currently supports the disappearing-
    message default TTL (seconds). Any participant may change it. Passing
    ``None`` disables disappearing mode for future messages.

    Raises:
        DMMessageNotFoundError: conversation does not exist
        SocialError(ConversationAccessDenied): caller is not a participant
        SocialError(InvalidInput): ttl is not a positive integer
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialDMSendAsUser)
    else:
        await authorize_database_session(session, PermissionCode.SocialDMSend)

    conv = (
        await session.exec(
            select(Conversation).where(Conversation.id == conversation_id)
        )
    ).first()
    if conv is None:
        raise DMMessageNotFoundError(conversation_id)

    await _verify_dm_participant(session, conversation_id, user_id)

    if default_message_ttl is not None:
        if not isinstance(default_message_ttl, int) or default_message_ttl <= 0:
            raise SocialError(
                ErrorCode.InvalidInput,
                "default_message_ttl must be a positive integer or null",
            )

    conv.default_message_ttl = default_message_ttl
    session.add(conv)
    await session.commit()
    await session.refresh(conv)

    logger.info(
        "Conversation %s default_message_ttl set to %s by user %s",
        conversation_id,
        default_message_ttl,
        user_id,
    )
    return conv


async def get_expired_dm_ids(session: AsyncSession, limit: int = 200) -> List[int]:
    """Return IDs of direct messages whose expiration time has passed."""
    now = datetime.now(timezone.utc)
    rows = (
        await session.exec(
            select(DirectMessage.id)
            .where(
                DirectMessage.expires_at != None,  # noqa: E711
                DirectMessage.expires_at <= now,
                DirectMessage.deleted == False,
            )
            .limit(limit)
        )
    ).all()
    return list(rows)


async def _hard_delete_dms(session: AsyncSession, message_ids: List[int]) -> None:
    """
    Hard-delete a set of direct messages and their associated rows, including
    the backing storage files for any attachments. Caller commits.
    """
    if not message_ids:
        return

    # Only the sender's own files are deleted (see _hard_delete_posts).
    att_rows = (
        await session.exec(
            select(DMAttachment, UserFile)
            .join(UserFile, DMAttachment.user_file_id == UserFile.id)
            .join(DirectMessage, DirectMessage.id == DMAttachment.direct_message_id)
            .where(
                col(DMAttachment.direct_message_id).in_(message_ids),
                UserFile.user_id == DirectMessage.sender_id,
            )
        )
    ).all()
    user_file_ids = [uf.id for _, uf in att_rows]
    storage_keys = [uf.storage_key for _, uf in att_rows if uf.storage_key]

    await session.exec(
        delete(DMAttachment).where(col(DMAttachment.direct_message_id).in_(message_ids))
    )
    await session.exec(
        delete(DMUnlock).where(col(DMUnlock.direct_message_id).in_(message_ids))
    )
    if user_file_ids:
        await session.exec(delete(UserFile).where(col(UserFile.id).in_(user_file_ids)))

    await session.exec(
        delete(DirectMessage).where(col(DirectMessage.id).in_(message_ids))
    )

    if storage_keys:
        try:
            from txwtf.core.storage import get_storage_backend

            storage = get_storage_backend()
            for key in storage_keys:
                try:
                    await storage.delete(key)
                except Exception as exc:  # pragma: no cover - best effort
                    logger.warning(f"Failed to delete storage key {key}: {exc}")
        except RuntimeError:
            pass


def _record_dm_gone(
    session: AsyncSession,
    message: DirectMessage,
    is_group: bool,
    reason: str,
    deleted_at: datetime,
) -> None:
    """
    Persist an anonymized tombstone for a direct message that is about to be
    hard-deleted (expired or deleted with its group).

    Disappearing / deleted DMs are removed irreversibly, which would otherwise
    erase all trace of message volume and paid-DM revenue from analytics. We
    record only non-content metadata (ids, group flag, paid/revenue figures,
    reason, timestamp) — never the message body. Added to the session but NOT
    committed here; flushed with the surrounding delete transaction.
    """
    event_code = (
        SystemLogEventCode.SocialDMExpired
        if reason == "expired"
        else SystemLogEventCode.SocialDMDeleted
    )
    payload = {
        "message_id": message.id,
        "conversation_id": message.conversation_id,
        "sender_id": message.sender_id,
        "is_group": bool(is_group),
        "was_paid": bool(getattr(message, "is_paid_content", False)),
        "revenue_scrip": str(getattr(message, "revenue_scrip", 0) or 0),
        "unlock_count": int(getattr(message, "unlock_count", 0) or 0),
        "reason": reason,
        "deleted_at": deleted_at.isoformat() if deleted_at else None,
    }
    session.add(
        SystemLog(
            event_code=int(event_code),
            event_time=deleted_at,
            event_desc=json.dumps(payload),
            user_id=message.sender_id,
        )
    )


async def get_dm_gone_stats(
    session: AsyncSession,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Aggregate analytics over hard-deleted (expired / deleted) direct messages.

    Reads the anonymized tombstones written by :func:`_record_dm_gone` so
    message-volume and paid-DM revenue remain measurable even though the
    messages themselves are gone. Optional ``since`` / ``until`` bound the
    ``event_time`` window. Returns totals plus a per-reason breakdown.
    """
    stmt = select(SystemLog).where(
        col(SystemLog.event_code).in_(
            [
                int(SystemLogEventCode.SocialDMExpired),
                int(SystemLogEventCode.SocialDMDeleted),
            ]
        )
    )
    if since is not None:
        stmt = stmt.where(SystemLog.event_time >= since)
    if until is not None:
        stmt = stmt.where(SystemLog.event_time <= until)

    rows = (await session.exec(stmt)).all()

    stats: Dict[str, Any] = {
        "total": 0,
        "expired": 0,
        "deleted": 0,
        "paid_count": 0,
        "revenue_scrip": Decimal("0"),
        "unlock_count": 0,
    }
    for row in rows:
        try:
            data = json.loads(row.event_desc) if row.event_desc else {}
        except (ValueError, TypeError):
            data = {}
        stats["total"] += 1
        reason = data.get("reason")
        if reason == "expired":
            stats["expired"] += 1
        elif reason == "deleted":
            stats["deleted"] += 1
        if data.get("was_paid"):
            stats["paid_count"] += 1
        try:
            stats["revenue_scrip"] += Decimal(str(data.get("revenue_scrip", "0")))
        except (InvalidOperation, ValueError, TypeError):
            pass
        try:
            stats["unlock_count"] += int(data.get("unlock_count", 0) or 0)
        except (ValueError, TypeError):
            pass

    stats["revenue_scrip"] = str(stats["revenue_scrip"])
    return stats


async def expire_dm(
    session: AsyncSession,
    message_id: int,
    emit_event: bool = True,
) -> bool:
    """
    Hard-delete an expired disappearing direct message and its attachments /
    unlock records. Irreversible. Returns True if the message was deleted.
    """
    message = await get_dm_internal(session, message_id)
    if message is None:
        return False

    conversation_id = message.conversation_id
    sender_id = message.sender_id

    conv = (
        await session.exec(
            select(Conversation).where(Conversation.id == conversation_id)
        )
    ).first()

    # Record an anonymized tombstone BEFORE the row is hard-deleted so analytics
    # retain message-volume / paid-DM metadata even though the content is gone.
    _record_dm_gone(
        session,
        message=message,
        is_group=bool(conv.is_group) if conv is not None else False,
        reason="expired",
        deleted_at=datetime.now(timezone.utc),
    )

    await _hard_delete_dms(session, [message_id])
    await session.commit()

    logger.info("Expired (hard-deleted) DM %s", message_id)

    if emit_event and conv is not None:
        try:
            event_bus = get_event_bus()
        except RuntimeError:
            event_bus = None
        if event_bus is not None:
            event = TxEvent(
                event_type=EventType.DM_MESSAGE_EXPIRED,
                category=EventCategory.SOCIAL,
                channel=f"social.dm.{conversation_id}",
                data={
                    "conversation_id": conversation_id,
                    "is_group": conv.is_group,
                    "message_id": message_id,
                    "sender_id": sender_id,
                },
                user_id=sender_id,
            )
            await event_bus.publish(event)

    return True


def _dm_expiration_fields(message: DirectMessage) -> Dict[str, Any]:
    """Build expiry-related response fields for a DM."""
    expires_at = message.expires_at
    time_remaining: Optional[int] = None
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
        time_remaining = max(0, int(remaining))
    return {
        "expires_at": message.expires_at,
        "is_ephemeral": bool(message.is_ephemeral),
        "time_remaining_seconds": time_remaining,
    }


# =============================================================================
# DM Group Chat Management (POST_TYPES feature 14)
# =============================================================================

SYSTEM_USER_ID = 0

# Roles allowed to perform group-management actions.
_GROUP_MANAGE_ROLES = ("owner", "admin")


async def _get_group_conversation(
    session: AsyncSession, conversation_id: int
) -> Conversation:
    """Load a group conversation or raise ConversationNotFound/InvalidInput."""
    conv = (
        await session.exec(
            select(Conversation).where(Conversation.id == conversation_id)
        )
    ).first()
    if conv is None:
        raise SocialError(ErrorCode.ConversationNotFound, "Conversation not found")
    if not conv.is_group:
        raise SocialError(ErrorCode.InvalidInput, "Not a group conversation")
    return conv


async def _get_active_participant(
    session: AsyncSession, conversation_id: int, user_id: int
) -> Optional[ConversationParticipant]:
    """Return a user's active (not-left) participant row, or None."""
    return (
        await session.exec(
            select(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.user_id == user_id,
                ConversationParticipant.left_at == None,  # noqa: E711
            )
        )
    ).first()


async def _create_system_message(
    session: AsyncSession,
    conversation_id: int,
    content: str,
) -> DirectMessage:
    """Insert a centered "system" event message authored by the system user.

    System messages are plain :class:`DirectMessage` rows with
    ``sender_id == SYSTEM_USER_ID`` and are rendered specially by the client.
    They are never paid or ephemeral. Does not commit.
    """
    message = DirectMessage(
        conversation_id=conversation_id,
        sender_id=SYSTEM_USER_ID,
        content=content,
        content_html=None,
    )
    session.add(message)
    await session.flush()
    return message


async def _username_for(session: AsyncSession, user_id: int) -> str:
    brief = await _get_user_brief(session, user_id)
    return brief.get("username", f"user{user_id}") if brief else f"user{user_id}"


async def add_group_participants(
    session: AsyncSession,
    conversation_id: int,
    inviter_id: int,
    user_ids: List[int],
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> List[int]:
    """
    Invite one or more users to an existing group conversation.

    The inviter must be an active owner/admin. Users already participating are
    skipped. Enforces ``Conversation.max_participants``. A system message and a
    ``GROUP_INVITE`` notification are produced per added user. Returns the list
    of user ids actually added.

    Raises:
        ConversationNotFound / InvalidInput (not a group)
        ConversationAccessDenied: inviter lacks permission
        InvalidInput: group is full
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = inviter_id
    if acting_user_id == inviter_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManageAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManage
        )

    conv = await _get_group_conversation(session, conversation_id)

    inviter = await _get_active_participant(session, conversation_id, inviter_id)
    if inviter is None or inviter.role not in _GROUP_MANAGE_ROLES:
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Only group owners/admins can add participants",
        )

    # Current active participant count.
    active_count = len(
        (
            await session.exec(
                select(ConversationParticipant.id).where(
                    ConversationParticipant.conversation_id == conversation_id,
                    ConversationParticipant.left_at == None,  # noqa: E711
                )
            )
        ).all()
    )

    added: List[int] = []
    create_notification = _get_create_notification()
    inviter_name = await _username_for(session, inviter_id)
    # Someone who has blocked the inviter isn't added.
    blockers = await _blockers_of(session, inviter_id, user_ids)

    # A guest has no /e2ee routes, so it can't join an encrypted group. The
    # whole list is checked first, so a refusal adds nobody.
    if conv.is_encrypted:
        joining = [u for u in user_ids if u != SYSTEM_USER_ID and u not in blockers]
        guests = set(
            (
                await session.exec(
                    select(User.id).where(
                        col(User.id).in_(joining),
                        User.is_guest == True,  # noqa: E712
                    )
                )
            ).all()
        )
        if guests:
            active = set(
                (
                    await session.exec(
                        select(ConversationParticipant.user_id).where(
                            ConversationParticipant.conversation_id == conversation_id,
                            ConversationParticipant.left_at == None,  # noqa: E711
                        )
                    )
                ).all()
            )
            if guests - active:
                raise SocialError(
                    ErrorCode.E2EEConversationHasGuest,
                    "Guests can't use end-to-end encryption, so a guest can't "
                    "join an encrypted group",
                )

    for uid in user_ids:
        if uid == SYSTEM_USER_ID or uid in blockers:
            continue
        # Skip users who are already active participants.
        existing = (
            await session.exec(
                select(ConversationParticipant).where(
                    ConversationParticipant.conversation_id == conversation_id,
                    ConversationParticipant.user_id == uid,
                )
            )
        ).first()
        if existing is not None and existing.left_at is None:
            continue

        if active_count >= conv.max_participants:
            raise SocialError(
                ErrorCode.InvalidInput,
                f"Group is full (max {conv.max_participants} participants)",
            )

        # Verify the user exists.
        user = (await session.exec(select(User).where(User.id == uid))).first()
        if user is None:
            continue

        if existing is not None:
            # Re-join: clear left_at, reset to member, record inviter.
            existing.left_at = None
            existing.role = "member"
            existing.invited_by_id = inviter_id
        else:
            session.add(
                ConversationParticipant(
                    conversation_id=conversation_id,
                    user_id=uid,
                    role="member",
                    invited_by_id=inviter_id,
                )
            )
        active_count += 1
        added.append(uid)

        target_name = await _username_for(session, uid)
        await _create_system_message(
            session,
            conversation_id,
            f"@{inviter_name} added @{target_name} to the group",
        )

        try:
            group_label = conv.name or "the group"
            await create_notification(
                session,
                uid,
                NotificationType.GROUP_INVITE,
                f"@{inviter_name} added you to '{group_label}'",
                related_id=conversation_id,
                related_type="conversation",
                extra_data={
                    "conversation_id": conversation_id,
                    "inviter_id": inviter_id,
                },
            )
        except Exception as exc:  # notification failures must not void the add
            logger.warning("group invite notification failed for user %s: %s", uid, exc)

    await session.commit()

    logger.info("User %s added %s to group %s", inviter_id, added, conversation_id)

    if emit_event and added:
        await _emit_group_event(
            conv, EventType.DM_PARTICIPANT_ADDED, {"user_ids": added, "by": inviter_id}
        )

    return added


async def remove_group_participant(
    session: AsyncSession,
    conversation_id: int,
    remover_id: int,
    target_user_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Remove (kick) a participant from a group. Soft-removes (sets ``left_at``)
    to preserve message history.

    The remover must be an active owner/admin. The group owner cannot be
    removed. Admins cannot remove other admins (only the owner can). A system
    message + ``GROUP_REMOVED`` notification are produced.

    Raises:
        ConversationNotFound / InvalidInput
        ConversationAccessDenied: remover lacks permission / illegal target
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = remover_id
    if acting_user_id == remover_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManageAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManage
        )

    conv = await _get_group_conversation(session, conversation_id)

    remover = await _get_active_participant(session, conversation_id, remover_id)
    if remover is None or remover.role not in _GROUP_MANAGE_ROLES:
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Only group owners/admins can remove participants",
        )

    target = await _get_active_participant(session, conversation_id, target_user_id)
    if target is None:
        raise SocialError(ErrorCode.InvalidInput, "User is not an active participant")

    if target.role == "owner":
        raise SocialError(
            ErrorCode.ConversationAccessDenied, "Cannot remove the group owner"
        )

    # Admins may not remove other admins; only the owner can.
    if target.role == "admin" and remover.role != "owner":
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Only the owner can remove an admin",
        )

    target.left_at = datetime.now(timezone.utc)

    remover_name = await _username_for(session, remover_id)
    target_name = await _username_for(session, target_user_id)
    await _create_system_message(
        session,
        conversation_id,
        f"@{remover_name} removed @{target_name} from the group",
    )

    create_notification = _get_create_notification()
    try:
        group_label = conv.name or "the group"
        await create_notification(
            session,
            target_user_id,
            NotificationType.GROUP_REMOVED,
            f"You were removed from '{group_label}'",
            related_id=conversation_id,
            related_type="conversation",
            extra_data={"conversation_id": conversation_id, "by": remover_id},
        )
    except Exception as exc:
        logger.warning(
            "group removal notification failed for user %s: %s", target_user_id, exc
        )

    await session.commit()

    logger.info(
        "User %s removed user %s from group %s",
        remover_id,
        target_user_id,
        conversation_id,
    )

    if emit_event:
        await _emit_group_event(
            conv,
            EventType.DM_PARTICIPANT_REMOVED,
            {"user_id": target_user_id, "by": remover_id},
        )

    return True


async def change_participant_role(
    session: AsyncSession,
    conversation_id: int,
    actor_id: int,
    target_user_id: int,
    role: str,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> ConversationParticipant:
    """
    Change a participant's role. Only the group owner may promote/demote, and
    only between ``admin`` and ``member``. The owner role is transferred via a
    separate flow (not exposed here).

    Raises:
        ConversationNotFound / InvalidInput
        ConversationAccessDenied: actor is not the owner
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = actor_id
    if acting_user_id == actor_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManageAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManage
        )

    if role not in ("admin", "member"):
        raise SocialError(ErrorCode.InvalidInput, "role must be 'admin' or 'member'")

    conv = await _get_group_conversation(session, conversation_id)

    actor = await _get_active_participant(session, conversation_id, actor_id)
    if actor is None or actor.role != "owner":
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Only the group owner can change roles",
        )

    target = await _get_active_participant(session, conversation_id, target_user_id)
    if target is None:
        raise SocialError(ErrorCode.InvalidInput, "User is not an active participant")
    if target.role == "owner":
        raise SocialError(ErrorCode.InvalidInput, "Cannot change the owner's role")

    target.role = role

    actor_name = await _username_for(session, actor_id)
    target_name = await _username_for(session, target_user_id)
    verb = "promoted" if role == "admin" else "demoted"
    await _create_system_message(
        session,
        conversation_id,
        f"@{actor_name} {verb} @{target_name} to {role}",
    )

    create_notification = _get_create_notification()
    try:
        group_label = conv.name or "the group"
        await create_notification(
            session,
            target_user_id,
            NotificationType.GROUP_ROLE_CHANGED,
            f"You are now {role} in '{group_label}'",
            related_id=conversation_id,
            related_type="conversation",
            extra_data={"conversation_id": conversation_id, "role": role},
        )
    except Exception as exc:
        logger.warning(
            "group role notification failed for user %s: %s", target_user_id, exc
        )

    await session.commit()
    await session.refresh(target)

    if emit_event:
        await _emit_group_event(
            conv,
            EventType.DM_PARTICIPANT_ROLE_CHANGED,
            {"user_id": target_user_id, "role": role, "by": actor_id},
        )

    return target


async def transfer_group_ownership(
    session: AsyncSession,
    conversation_id: int,
    actor_id: int,
    target_user_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> ConversationParticipant:
    """
    Transfer group ownership from the current owner (``actor_id``) to another
    active participant (``target_user_id``). The target becomes ``owner`` and
    the former owner is demoted to ``admin``.

    Raises:
        ConversationNotFound / InvalidInput
        ConversationAccessDenied: actor is not the owner
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = actor_id
    if acting_user_id == actor_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManageAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManage
        )

    if target_user_id == actor_id:
        raise SocialError(
            ErrorCode.InvalidInput, "Cannot transfer ownership to yourself"
        )

    conv = await _get_group_conversation(session, conversation_id)

    actor = await _get_active_participant(session, conversation_id, actor_id)
    if actor is None or actor.role != "owner":
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Only the group owner can transfer ownership",
        )

    target = await _get_active_participant(session, conversation_id, target_user_id)
    if target is None:
        raise SocialError(ErrorCode.InvalidInput, "User is not an active participant")

    target.role = "owner"
    actor.role = "admin"

    actor_name = await _username_for(session, actor_id)
    target_name = await _username_for(session, target_user_id)
    await _create_system_message(
        session,
        conversation_id,
        f"@{actor_name} transferred ownership to @{target_name}",
    )

    create_notification = _get_create_notification()
    try:
        group_label = conv.name or "the group"
        await create_notification(
            session,
            target_user_id,
            NotificationType.GROUP_ROLE_CHANGED,
            f"You are now the owner of '{group_label}'",
            related_id=conversation_id,
            related_type="conversation",
            extra_data={"conversation_id": conversation_id, "role": "owner"},
        )
    except Exception as exc:
        logger.warning(
            "group ownership notification failed for user %s: %s",
            target_user_id,
            exc,
        )

    await session.commit()
    await session.refresh(target)
    await session.refresh(actor)

    if emit_event:
        await _emit_group_event(
            conv,
            EventType.DM_PARTICIPANT_ROLE_CHANGED,
            {"user_id": target_user_id, "role": "owner", "by": actor_id},
        )
        await _emit_group_event(
            conv,
            EventType.DM_PARTICIPANT_ROLE_CHANGED,
            {"user_id": actor_id, "role": "admin", "by": actor_id},
        )

    return target


async def leave_group(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Leave a group conversation (soft-remove self). The owner cannot leave while
    other participants remain unless ownership is transferred first; if the
    owner is the last participant, leaving deletes the group.

    Raises:
        ConversationNotFound / InvalidInput
        ConversationAccessDenied: owner attempting to leave with others present
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = user_id
    if acting_user_id == user_id:
        await authorize_database_session(session, PermissionCode.SocialDMSendAsUser)
    else:
        await authorize_database_session(session, PermissionCode.SocialDMSend)

    conv = await _get_group_conversation(session, conversation_id)

    me = await _get_active_participant(session, conversation_id, user_id)
    if me is None:
        raise SocialError(ErrorCode.InvalidInput, "You are not an active participant")

    others = (
        await session.exec(
            select(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.user_id != user_id,
                ConversationParticipant.left_at == None,  # noqa: E711
            )
        )
    ).all()

    if me.role == "owner" and others:
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Transfer ownership before leaving the group",
        )

    me.left_at = datetime.now(timezone.utc)

    my_name = await _username_for(session, user_id)
    await _create_system_message(session, conversation_id, f"@{my_name} left the group")
    await session.commit()

    logger.info("User %s left group %s", user_id, conversation_id)

    if emit_event:
        await _emit_group_event(
            conv, EventType.DM_PARTICIPANT_REMOVED, {"user_id": user_id, "left": True}
        )

    # If the owner was the last participant, clean up the now-empty group.
    if me.role == "owner" and not others:
        await delete_group(
            session, conversation_id, user_id, emit_event=emit_event, _force=True
        )

    return True


async def update_group(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    name: Optional[str] = None,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> Conversation:
    """
    Rename a group conversation. Only owner/admin may rename. Disappearing-
    message TTL is managed separately by :func:`update_conversation_settings`.

    Raises:
        ConversationNotFound / InvalidInput
        ConversationAccessDenied: caller lacks permission
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = user_id
    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManageAsUser
        )
    else:
        await authorize_database_session(
            session, PermissionCode.SocialConversationManage
        )

    conv = await _get_group_conversation(session, conversation_id)

    actor = await _get_active_participant(session, conversation_id, user_id)
    if actor is None or actor.role not in _GROUP_MANAGE_ROLES:
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Only group owners/admins can rename the group",
        )

    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            raise SocialError(ErrorCode.InvalidInput, "Group name cannot be empty")
        if len(cleaned) > 256:
            raise SocialError(ErrorCode.InvalidInput, "Group name too long")
        old_name = conv.name
        conv.name = cleaned
        session.add(conv)

        actor_name = await _username_for(session, user_id)
        await _create_system_message(
            session,
            conversation_id,
            f"@{actor_name} renamed the group to '{cleaned}'",
        )
        logger.info(
            "User %s renamed group %s (%r -> %r)",
            user_id,
            conversation_id,
            old_name,
            cleaned,
        )

    await session.commit()
    await session.refresh(conv)

    if emit_event:
        await _emit_group_event(
            conv, EventType.DM_CONVERSATION_UPDATED, {"name": conv.name}
        )

    return conv


async def delete_group(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
    _force: bool = False,
) -> bool:
    """
    Delete a group conversation and hard-delete all its messages, attachments,
    participants and reactions. Owner-only (``_force`` bypasses the role check
    for internal cleanup when the last owner leaves).

    Raises:
        ConversationNotFound / InvalidInput
        ConversationAccessDenied: caller is not the owner
    """
    if not _force:
        authorize_database_session = _get_authorize_database_session()
        if acting_user_id is None:
            acting_user_id = user_id
        if acting_user_id == user_id:
            await authorize_database_session(
                session, PermissionCode.SocialConversationManageAsUser
            )
        else:
            await authorize_database_session(
                session, PermissionCode.SocialConversationManage
            )

    conv = await _get_group_conversation(session, conversation_id)

    if not _force:
        actor = await _get_active_participant(session, conversation_id, user_id)
        if actor is None or actor.role != "owner":
            raise SocialError(
                ErrorCode.ConversationAccessDenied,
                "Only the group owner can delete the group",
            )

    # Hard-delete all messages (and their attachments/unlocks/reactions).
    messages = (
        await session.exec(
            select(DirectMessage).where(
                DirectMessage.conversation_id == conversation_id
            )
        )
    ).all()
    messages = list(messages)
    msg_ids = [m.id for m in messages]
    if msg_ids:
        # Record anonymized tombstones before the messages are hard-deleted so
        # analytics retain message-volume / paid-DM metadata.
        deleted_at = datetime.now(timezone.utc)
        for m in messages:
            _record_dm_gone(
                session,
                message=m,
                is_group=True,
                reason="deleted",
                deleted_at=deleted_at,
            )
        await session.exec(
            delete(DMReaction).where(col(DMReaction.direct_message_id).in_(msg_ids))
        )
        await _hard_delete_dms(session, msg_ids)

    # Its calls go with it: call.conversation_id has no ON DELETE.
    from txwtf.core.calls import delete_calls
    from txwtf.core.model import Call

    await delete_calls(session, Call.conversation_id == conversation_id)
    await session.exec(
        delete(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation_id
        )
    )
    await session.exec(delete(Conversation).where(Conversation.id == conversation_id))
    await session.commit()

    logger.info("Group %s deleted by user %s", conversation_id, user_id)

    if emit_event:
        try:
            event_bus = get_event_bus()
        except RuntimeError:
            event_bus = None
        if event_bus is not None:
            await event_bus.publish(
                TxEvent(
                    event_type=EventType.DM_CONVERSATION_DELETED,
                    category=EventCategory.SOCIAL,
                    channel=f"social.dm.{conversation_id}",
                    data={"conversation_id": conversation_id},
                    user_id=user_id,
                )
            )

    return True


async def get_conversation_participants(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    acting_user_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    List active participants of a conversation with their roles. The caller
    must be an active participant.

    Returns: ``[{"user_id", "username", "name", "avatar_url", "role",
    "invited_by_id"}]``.
    """
    authorize_database_session = _get_authorize_database_session()
    if acting_user_id is None:
        acting_user_id = user_id
    await authorize_database_session(session, PermissionCode.SocialDMReadAsUser)

    conv = (
        await session.exec(
            select(Conversation).where(Conversation.id == conversation_id)
        )
    ).first()
    if conv is None:
        raise SocialError(ErrorCode.ConversationNotFound, "Conversation not found")

    await _verify_dm_participant(session, conversation_id, user_id)

    rows = (
        await session.exec(
            select(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.left_at == None,  # noqa: E711
            )
        )
    ).all()

    participants: List[Dict[str, Any]] = []
    for p in rows:
        brief = await _get_user_brief(session, p.user_id)
        participants.append(
            {
                "user_id": p.user_id,
                "username": brief.get("username") if brief else None,
                "name": brief.get("name") if brief else None,
                "avatar_url": brief.get("avatar_url") if brief else None,
                "role": p.role,
                "invited_by_id": p.invited_by_id,
            }
        )
    return participants


async def _emit_group_event(
    conv: Conversation,
    event_type: EventType,
    extra: Dict[str, Any],
) -> None:
    """Publish a group-management event to the conversation channel."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return
    if event_bus is None:
        return
    data = {"conversation_id": conv.id, "is_group": conv.is_group}
    data.update(extra or {})
    await event_bus.publish(
        TxEvent(
            event_type=event_type,
            category=EventCategory.SOCIAL,
            channel=f"social.dm.{conv.id}",
            data=data,
            user_id=conv.creator_id,
        )
    )


# =============================================================================
# Direct Message Reactions (POST_TYPES feature 13)
# =============================================================================


async def _emit_dm_reaction_event(
    session: AsyncSession,
    message: DirectMessage,
    user_id: int,
    emoji_name: str,
    event_type: EventType,
) -> None:
    """Publish a DM reaction add/remove event to the conversation channel."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return
    if event_bus is None:
        return

    conv = (
        await session.exec(
            select(Conversation).where(Conversation.id == message.conversation_id)
        )
    ).first()
    if conv is None:
        return

    event = TxEvent(
        event_type=event_type,
        category=EventCategory.SOCIAL,
        channel=f"social.dm.{conv.id}",
        data={
            "conversation_id": conv.id,
            "is_group": conv.is_group,
            "message_id": message.id,
            "sender_id": message.sender_id,
            "user_id": user_id,
            "emoji": emoji_name,
            "reaction_count": message.reaction_count or 0,
        },
        user_id=user_id,
    )
    await event_bus.publish(event)


async def add_dm_reaction(
    session: AsyncSession,
    user_id: int,
    message_id: int,
    emoji_name: str = "heart",
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> DMReaction:
    """
    Add an emoji reaction to a direct message.

    The caller must be a participant in the conversation. Re-reacting with the
    same emoji is idempotent. A previously removed reaction is revived rather
    than re-inserted, avoiding a unique-constraint collision on
    ``(user_id, direct_message_id, emoji_id)``.

    Raises:
        DMMessageNotFoundError: message does not exist / is deleted
        SocialError(ConversationAccessDenied): caller is not a participant
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialDMReactionCreateAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialDMReactionCreate)

    message = await get_dm_internal(session, message_id)
    if message is None:
        raise DMMessageNotFoundError(message_id)

    await _verify_dm_participant(session, message.conversation_id, user_id)
    # As for sending: in a 1:1 conversation, someone the other side has
    # blocked can't react either.
    if await blocked_in_conversation(session, message.conversation_id, user_id):
        raise _conversation_refused()

    emoji = await get_or_create_emoji(session, emoji_name)

    stmt = select(DMReaction).where(
        DMReaction.user_id == user_id,
        DMReaction.direct_message_id == message_id,
        DMReaction.emoji_id == emoji.id,
    )
    existing = (await session.exec(stmt)).first()

    if existing is not None and not existing.deleted:
        return existing  # already reacted with this emoji

    if existing is not None:
        existing.deleted = False
        reaction = existing
    else:
        reaction = DMReaction(
            user_id=user_id,
            direct_message_id=message_id,
            emoji_id=emoji.id,
        )
        session.add(reaction)

    from sqlalchemy import update

    await session.exec(
        update(DirectMessage)
        .where(DirectMessage.id == message_id)
        .values(reaction_count=DirectMessage.reaction_count + 1)
    )

    # Notify the message author (unless they reacted to their own message).
    if message.sender_id != user_id:
        create_notification = _get_create_notification()
        try:
            reactor = await _get_user_brief(session, user_id)
            reactor_name = (
                reactor.get("username", f"user{user_id}")
                if reactor
                else f"user{user_id}"
            )
            display = emoji.unicode or f":{emoji_name}:"
            await create_notification(
                session,
                message.sender_id,
                NotificationType.DM_REACTION,
                f"{display} @{reactor_name} reacted to your message",
                related_id=message.conversation_id,
                related_type="conversation",
                extra_data={
                    "message_id": message_id,
                    "conversation_id": message.conversation_id,
                    "reactor_id": user_id,
                    "emoji": emoji_name,
                },
            )
        except Exception as exc:  # notification failures must not void reaction
            logger.warning(
                "dm reaction notification failed for msg %s: %s", message_id, exc
            )

    await session.commit()
    await session.refresh(reaction)
    await session.refresh(message)

    logger.info("User %s reacted to DM %s with %s", user_id, message_id, emoji_name)

    if emit_event:
        await _emit_dm_reaction_event(
            session, message, user_id, emoji_name, EventType.DM_REACTION_ADDED
        )

    return reaction


async def remove_dm_reaction(
    session: AsyncSession,
    user_id: int,
    message_id: int,
    emoji_name: str = "heart",
    emit_event: bool = True,
    acting_user_id: Optional[int] = None,
) -> bool:
    """
    Remove the current user's emoji reaction from a direct message.

    Returns True if a reaction was removed, False if none existed.

    Raises:
        DMMessageNotFoundError: message does not exist / is deleted
        SocialError(ConversationAccessDenied): caller is not a participant
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = user_id

    if acting_user_id == user_id:
        await authorize_database_session(
            session, PermissionCode.SocialDMReactionDeleteAsUser
        )
    else:
        await authorize_database_session(session, PermissionCode.SocialDMReactionDelete)

    message = await get_dm_internal(session, message_id)
    if message is None:
        raise DMMessageNotFoundError(message_id)

    await _verify_dm_participant(session, message.conversation_id, user_id)

    emoji = (await session.exec(select(Emoji).where(Emoji.name == emoji_name))).first()
    if emoji is None:
        return False

    stmt = select(DMReaction).where(
        DMReaction.user_id == user_id,
        DMReaction.direct_message_id == message_id,
        DMReaction.emoji_id == emoji.id,
        DMReaction.deleted == False,  # noqa: E712
    )
    reaction = (await session.exec(stmt)).first()
    if reaction is None:
        return False

    reaction.deleted = True

    from sqlalchemy import update, case

    await session.exec(
        update(DirectMessage)
        .where(DirectMessage.id == message_id)
        .values(
            reaction_count=case(
                (DirectMessage.reaction_count > 0, DirectMessage.reaction_count - 1),
                else_=0,
            )
        )
    )

    await session.commit()
    await session.refresh(message)

    logger.info(
        "User %s removed %s reaction from DM %s", user_id, emoji_name, message_id
    )

    if emit_event:
        await _emit_dm_reaction_event(
            session, message, user_id, emoji_name, EventType.DM_REACTION_REMOVED
        )

    return True


async def get_dm_reactions(
    session: AsyncSession,
    message_id: int,
    viewer_user_id: int,
    acting_user_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    List reactions on a direct message, grouped by emoji.

    Returns: ``[{"emoji": "heart", "unicode": "❤️", "url": None, "count": 3,
    "me": True}]`` where ``me`` indicates the viewer reacted with that emoji and
    ``url`` is the custom-emoji image (``None`` for unicode emoji).

    Raises:
        DMMessageNotFoundError: message does not exist / is deleted
        SocialError(ConversationAccessDenied): caller is not a participant
    """
    authorize_database_session = _get_authorize_database_session()

    if acting_user_id is None:
        acting_user_id = viewer_user_id

    await authorize_database_session(session, PermissionCode.SocialDMReactionReadAsUser)

    message = await get_dm_internal(session, message_id)
    if message is None:
        raise DMMessageNotFoundError(message_id)

    await _verify_dm_participant(session, message.conversation_id, viewer_user_id)

    from sqlalchemy import case

    stmt = (
        select(
            Emoji.name,
            Emoji.unicode,
            Emoji.url,
            func.count(DMReaction.id).label("count"),
            func.max(case((DMReaction.user_id == viewer_user_id, 1), else_=0)).label(
                "me"
            ),
        )
        .select_from(DMReaction)
        .join(Emoji, DMReaction.emoji_id == Emoji.id)
        .where(
            DMReaction.direct_message_id == message_id,
            DMReaction.deleted == False,  # noqa: E712
        )
        .group_by(Emoji.name, Emoji.unicode, Emoji.url)
    )
    rows = await session.exec(stmt)

    reactions: List[Dict[str, Any]] = []
    for row in rows:
        reactions.append(
            {
                "emoji": row[0],
                "unicode": row[1],
                "url": row[2],
                "count": row[3],
                "me": bool(row[4]),
            }
        )
    return reactions


# =============================================================================
# View Tracking
# =============================================================================


async def record_post_view(
    session: AsyncSession,
    post_id: int,
    viewer_user_id: Optional[int] = None,
    referrer: Optional[str] = None,
    user_agent: Optional[str] = None,
    remote_addr: Optional[str] = None,
) -> PostView:
    """Record a view of a post and update counters.

    For authenticated viewers `view_count` and `post_view_count` track
    *unique* viewers (the first view by a given user bumps the counts;
    subsequent views by the same user only append a PostView row for
    analytics). Views by the post author never bump counts. Anonymous
    views (viewer_user_id is None) always bump counts since we have no
    reliable way to dedupe them.
    """
    # Get the post to find the author
    post = await get_post_internal(session, post_id)
    if not post:
        raise PostNotFoundError(post_id)

    # Don't count views from the post author
    if viewer_user_id and viewer_user_id == post.user_id:
        # Still create view record for analytics but don't increment counts
        view = PostView(
            post_id=post_id,
            viewer_user_id=viewer_user_id,
            referrer=referrer,
            user_agent=user_agent,
            remote_addr=remote_addr,
        )
        session.add(view)
        await session.commit()
        return view

    # For authenticated viewers, only bump counts on the FIRST view so
    # view_count reflects unique viewers. Anonymous views always bump.
    is_first_view = True
    if viewer_user_id is not None:
        existing_stmt = select(PostView.id).where(
            PostView.post_id == post_id,
            PostView.viewer_user_id == viewer_user_id,
        )
        existing_result = await session.exec(existing_stmt)
        if existing_result.first() is not None:
            is_first_view = False

    view = PostView(
        post_id=post_id,
        viewer_user_id=viewer_user_id,
        referrer=referrer,
        user_agent=user_agent,
        remote_addr=remote_addr,
    )
    session.add(view)

    if is_first_view:
        # Update post view count
        await _increment_post_count(session, post_id, "view_count")

        # Update user's total post view count
        await _increment_user_count(session, post.user_id, "post_view_count")

    await session.commit()
    return view


async def record_profile_view(
    session: AsyncSession,
    profile_user_id: int,
    viewer_user_id: Optional[int] = None,
) -> bool:
    """
    Record a view of a user profile and increment their view count.

    Does not count if viewer is the profile owner.

    Returns True if view was counted, False if skipped.
    """
    # Don't count self-views
    if viewer_user_id and viewer_user_id == profile_user_id:
        return False

    # Increment the user's profile view count
    await _increment_user_count(session, profile_user_id, "view_count")
    await session.commit()
    return True


# =============================================================================
# Helper Functions
# =============================================================================


async def _can_view_post(
    session: AsyncSession,
    post: Post,
    viewer_user_id: Optional[int],
) -> bool:
    """Check if a user can view a post based on visibility."""
    if post.visibility == PostVisibility.PUBLIC:
        return True

    if post.visibility == PostVisibility.UNLISTED:
        return True  # Accessible via direct link

    if viewer_user_id is None:
        return False  # Anonymous can only see public/unlisted

    # Author can always see their own posts
    if post.user_id == viewer_user_id:
        return True

    if post.visibility == PostVisibility.FOLLOWERS:
        # Check if viewer follows the author
        return await is_following(session, viewer_user_id, post.user_id)

    if post.visibility == PostVisibility.GROUP:
        # Check if viewer is in the group
        if post.visible_to_group_id:
            # Would need to check group membership here
            # For now, return False - need to integrate with group system
            return False

    if post.visibility == PostVisibility.PRIVATE:
        # Private posts can be seen by mutual followers (both follow each other)
        viewer_follows_author = await is_following(
            session, viewer_user_id, post.user_id
        )
        author_follows_viewer = await is_following(
            session, post.user_id, viewer_user_id
        )
        return viewer_follows_author and author_follows_viewer

    return False


def _post_visible_condition(viewer_user_id: Optional[int]):
    """SQL predicate matching ``_can_view_post`` for ``viewer_user_id``.

    Lets list queries count and page only the posts the viewer may see.
    Keep the two in step: public and unlisted posts for everyone; for a
    signed-in viewer also their own posts, followers-only posts by authors
    they follow, and private posts by mutual follows. Group posts are not
    visible to others (``_can_view_post`` has no group check yet).
    """
    open_cond = Post.visibility.in_([PostVisibility.PUBLIC, PostVisibility.UNLISTED])
    if viewer_user_id is None:
        return open_cond
    viewer_follows_author = (
        select(Follow.id)
        .where(
            Follow.follower_id == viewer_user_id,
            Follow.following_id == Post.user_id,
        )
        .exists()
    )
    author_follows_viewer = (
        select(Follow.id)
        .where(
            Follow.follower_id == Post.user_id,
            Follow.following_id == viewer_user_id,
        )
        .exists()
    )
    return or_(
        open_cond,
        Post.user_id == viewer_user_id,
        and_(Post.visibility == PostVisibility.FOLLOWERS, viewer_follows_author),
        and_(
            Post.visibility == PostVisibility.PRIVATE,
            viewer_follows_author,
            author_follows_viewer,
        ),
    )


async def _process_hashtags(
    session: AsyncSession,
    post_id: int,
    user_id: int,
    tag_names: List[str],
) -> List[Tag]:
    """Create or update hashtags and link them to post."""
    tags = []

    # Dedupe case-insensitively, preserving first-seen order. A single post may
    # mention the same tag multiple times in its body; PostTag has a unique
    # constraint on (post_id, tag_id), and tag.post_count must only advance once.
    seen: set = set()
    unique_names: List[str] = []
    for raw in tag_names:
        key = raw.lower()
        if key in seen:
            continue
        seen.add(key)
        unique_names.append(raw)

    for name in unique_names:
        name_lower = name.lower()
        slug = slugify_tag(name_lower)

        # Get or create tag
        stmt = select(Tag).where(Tag.name == name_lower)
        result = await session.exec(stmt)
        tag = result.first()

        if tag is None:
            tag = Tag(
                name=name_lower,
                slug=slug,
                created_by_user_id=user_id,
                owner_user_id=user_id,  # First user to create becomes owner
            )
            session.add(tag)
            await session.flush()

        # Update tag stats
        tag.post_count += 1
        tag.last_used_at = datetime.now(timezone.utc)

        # Create post-tag association
        post_tag = PostTag(
            post_id=post_id,
            tag_id=tag.id,
        )
        session.add(post_tag)

        tags.append(tag)

    return tags


async def _process_mentions(
    session: AsyncSession,
    post_id: int,
    usernames: List[str],
) -> List[User]:
    """Create mention associations and return mentioned users."""
    mentioned_users = []

    # Mention has a unique constraint on (post_id, user_id); dedupe input so a
    # post that mentions the same handle twice does not blow up on insert.
    seen: set = set()
    unique_usernames: List[str] = []
    for u in usernames:
        key = u.lower()
        if key in seen:
            continue
        seen.add(key)
        unique_usernames.append(u)

    for username in unique_usernames:
        # Find user by username
        stmt = select(User).where(User.username == username)
        result = await session.exec(stmt)
        user = result.first()

        if user:
            # Create mention
            mention = Mention(
                post_id=post_id,
                user_id=user.id,
            )
            session.add(mention)
            mentioned_users.append(user)

    return mentioned_users


async def _clear_post_tags(session: AsyncSession, post_id: int):
    """Remove all tag associations for a post."""
    stmt = select(PostTag).where(PostTag.post_id == post_id)
    result = await session.exec(stmt)
    for pt in result:
        await session.delete(pt)


async def _clear_post_mentions(session: AsyncSession, post_id: int):
    """Remove all mention associations for a post."""
    stmt = select(Mention).where(Mention.post_id == post_id)
    result = await session.exec(stmt)
    for m in result:
        await session.delete(m)


async def _increment_post_count(session: AsyncSession, post_id: int, field: str):
    """Increment a denormalized count on a post using UPDATE statement."""
    from sqlalchemy import update

    stmt = (
        update(Post)
        .where(Post.id == post_id)
        .values(**{field: getattr(Post, field) + 1})
    )
    await session.exec(stmt)


async def _decrement_post_count(session: AsyncSession, post_id: int, field: str):
    """Decrement a denormalized count on a post using UPDATE statement."""
    from sqlalchemy import update, case

    # Use case() to ensure we don't go below 0
    stmt = (
        update(Post)
        .where(Post.id == post_id)
        .values(
            **{
                field: case(
                    (getattr(Post, field) > 0, getattr(Post, field) - 1), else_=0
                )
            }
        )
    )
    await session.exec(stmt)


async def _increment_user_count(session: AsyncSession, user_id: int, field: str):
    """Increment a denormalized count on a user using UPDATE statement."""
    from sqlalchemy import update

    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(**{field: getattr(User, field) + 1})
    )
    await session.exec(stmt)


async def _decrement_user_count(session: AsyncSession, user_id: int, field: str):
    """Decrement a denormalized count on a user using UPDATE statement."""
    from sqlalchemy import update, case

    # Use case() to ensure we don't go below 0
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(
            **{
                field: case(
                    (getattr(User, field) > 0, getattr(User, field) - 1), else_=0
                )
            }
        )
    )
    await session.exec(stmt)


# =============================================================================
# Event Emission
# =============================================================================


async def _get_user_brief(session: AsyncSession, user_id: int) -> Dict[str, Any]:
    """Get brief user info for event payloads."""
    stmt = select(User).where(User.id == user_id)
    result = await session.exec(stmt)
    user = result.first()

    if user:
        # Fetch user emblems
        emblems_stmt = (
            select(UserEmblem)
            .where(UserEmblem.user_id == user_id)
            .where(
                (UserEmblem.expires_at == None)
                | (UserEmblem.expires_at > datetime.now(timezone.utc))
            )
        )
        emblems_result = await session.exec(emblems_stmt)
        emblems = emblems_result.all()

        emblems_list = [
            {
                "type": e.emblem_type,
                "name": e.name,
                "icon": e.icon,
                "color": e.color,
            }
            for e in emblems
        ]

        # Resolve avatar URL (handles avatar_file_id and legacy avatar_url)
        resolve_avatar = _get_resolve_user_avatar_url()
        avatar_url = await resolve_avatar(session, user)

        return {
            "id": user.id,
            "username": user.username,
            "name": user.name,
            "avatar_url": avatar_url,
            "status": user.status,
            "is_admin": user.is_admin,
            "emblems": emblems_list,
            "last_login_country": user.last_login_country,
        }
    return {}


async def _post_to_dict(session: AsyncSession, post: Post) -> Dict[str, Any]:
    """Convert post to dict for event payload."""
    author = await _get_user_brief(session, post.user_id)

    return {
        "id": post.id,
        "user_id": post.user_id,
        "author": author,
        "content": post.content,
        "content_html": post.content_html,
        "visibility": post.visibility.value,
        "reply_to_id": post.reply_to_id,
        "repost_id": post.repost_id,
        "thread_root_id": post.thread_root_id,
        "reply_count": post.reply_count,
        "repost_count": post.repost_count,
        "reaction_count": post.reaction_count,
        "view_count": post.view_count,
        "created_at": post.created_at.isoformat() if post.created_at else None,
    }


async def _emit_post_created_event(
    session: AsyncSession,
    post: Post,
    mentioned_users: List[User],
):
    """Emit event when post is created."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return  # Event bus not initialized

    post_data = await _post_to_dict(session, post)

    # The event payload carries the full post content, so an @mention must not
    # push a non-public post to someone outside its audience. Only mentioned
    # users who could fetch the post themselves are targeted below.
    visible_mentioned_users = [
        u for u in mentioned_users if await _can_view_post(session, post, u.id)
    ]

    # Determine target users (author's followers + mentioned users)
    target_user_ids = [u.id for u in visible_mentioned_users]

    # Get followers if public post
    if post.visibility == PostVisibility.PUBLIC:
        followers, _ = await get_followers(session, post.user_id, limit=1000)
        target_user_ids.extend(followers)

    event = TxEvent(
        event_type=EventType.POST_CREATED,
        category=EventCategory.SOCIAL,
        channel=f"social.user.{post.user_id}",
        data={"post": post_data},
        user_id=post.user_id,
        target_user_ids=list(set(target_user_ids)),
    )

    await event_bus.publish(event)

    # Also publish to public channel for public posts
    if post.visibility == PostVisibility.PUBLIC:
        public_event = TxEvent(
            event_type=EventType.POST_CREATED,
            category=EventCategory.SOCIAL,
            channel="social.public",
            data={"post": post_data},
            user_id=post.user_id,
        )
        await event_bus.publish(public_event)

    # Emit mention events
    for user in visible_mentioned_users:
        mention_event = TxEvent(
            event_type=EventType.USER_MENTIONED,
            category=EventCategory.SOCIAL,
            channel=f"social.user.{user.id}",
            data={
                "post": post_data,
                "mentioned_by": await _get_user_brief(session, post.user_id),
            },
            user_id=post.user_id,
            target_user_ids=[user.id],
        )
        await event_bus.publish(mention_event)


async def _emit_post_updated_event(post: Post):
    """Emit event when post is updated."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    event = TxEvent(
        event_type=EventType.POST_UPDATED,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post.id}",
        data={"post_id": post.id},
        user_id=post.user_id,
    )
    await event_bus.publish(event)


async def _emit_post_deleted_event(post: Post):
    """Emit event when post is deleted."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    event = TxEvent(
        event_type=EventType.POST_DELETED,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post.id}",
        data={"post_id": post.id},
        user_id=post.user_id,
    )
    await event_bus.publish(event)


async def _emit_post_expired_event(post_id: int, author_id: int):
    """Emit event when a disappearing post is hard-deleted on expiration."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    event = TxEvent(
        event_type=EventType.POST_EXPIRED,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post_id}",
        data={"post_id": post_id},
        user_id=author_id,
    )
    await event_bus.publish(event)


async def _emit_reaction_event(
    session: AsyncSession,
    reaction: Reaction,
    post: Post,
    event_type: EventType,
):
    """Emit event for reaction add/remove."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    # Get emoji name
    emoji_stmt = select(Emoji).where(Emoji.id == reaction.emoji_id)
    emoji_result = await session.exec(emoji_stmt)
    emoji = emoji_result.first()

    event = TxEvent(
        event_type=event_type,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post.id}",
        data={
            "post_id": post.id,
            "user_id": reaction.user_id,
            "user": await _get_user_brief(session, reaction.user_id),
            "emoji": emoji.name if emoji else "heart",
            "reaction_count": post.reaction_count,
        },
        user_id=reaction.user_id,
        target_user_ids=[post.user_id],  # Notify post author
    )
    await event_bus.publish(event)


async def _emit_tip_event(
    session: AsyncSession,
    tip: PostTip,
    post: Post,
):
    """Emit event for a post tip."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    event = TxEvent(
        event_type=EventType.POST_TIPPED,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post.id}",
        data={
            "post_id": post.id,
            "user_id": tip.user_id,
            "user": await _get_user_brief(session, tip.user_id),
            "amount": str(tip.amount),
            "net_amount": str(tip.net_amount),
            "tip_count": post.tip_count,
        },
        user_id=tip.user_id,
        target_user_ids=[post.user_id],  # Notify post author
    )
    await event_bus.publish(event)


async def _emit_unlock_event(
    session: AsyncSession,
    unlock: PostUnlock,
    post: Post,
):
    """Emit event for a paid-post unlock."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    event = TxEvent(
        event_type=EventType.POST_UNLOCKED,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post.id}",
        data={
            "post_id": post.id,
            "user_id": unlock.user_id,
            "user": await _get_user_brief(session, unlock.user_id),
            "amount": str(unlock.amount_paid),
            "net_amount": str(unlock.net_amount),
            "unlock_count": post.unlock_count,
        },
        user_id=unlock.user_id,
        target_user_ids=[post.user_id],  # Notify post author
    )
    await event_bus.publish(event)


async def _emit_promote_event(
    session: AsyncSession,
    promotion: PostPromotion,
    post: Post,
):
    """Emit event for a paid post promotion."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    event = TxEvent(
        event_type=EventType.POST_PROMOTED,
        category=EventCategory.SOCIAL,
        channel=f"social.post.{post.id}",
        data={
            "post_id": post.id,
            "user_id": promotion.user_id,
            "tier": promotion.promotion_tier,
            "amount_paid": str(promotion.amount_paid),
            "promoted_until": (
                post.promoted_until.isoformat() if post.promoted_until else None
            ),
        },
        user_id=promotion.user_id,
        target_user_ids=[post.user_id],
    )
    await event_bus.publish(event)


async def _emit_follow_event(
    session: AsyncSession,
    follow: Follow,
    event_type: EventType,
):
    """Emit event for follow/unfollow."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    follower = await _get_user_brief(session, follow.follower_id)
    following = await _get_user_brief(session, follow.following_id)

    # Notify the followed user
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.SOCIAL,
        channel=f"social.user.{follow.following_id}",
        data={
            "follower": follower,
            "following": following,
        },
        user_id=follow.follower_id,
        target_user_ids=[follow.following_id],
    )
    await event_bus.publish(event)


async def _emit_dm_event(
    conv: Conversation,
    message: Optional[DirectMessage],
    event_type: EventType,
    read_by_user_id: Optional[int] = None,
):
    """Emit event for DM operations."""
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return

    data = {
        "conversation_id": conv.id,
        "is_group": conv.is_group,
    }

    if message:
        data["message"] = {
            "id": message.id,
            "sender_id": message.sender_id,
            "content": message.content,
            "content_html": message.content_html,
            "created_at": (
                message.created_at.isoformat() if message.created_at else None
            ),
        }

    if read_by_user_id:
        data["read_by_user_id"] = read_by_user_id

    event = TxEvent(
        event_type=event_type,
        category=EventCategory.SOCIAL,
        channel=f"social.dm.{conv.id}",
        data=data,
        user_id=message.sender_id if message else None,
    )
    await event_bus.publish(event)


# =============================================================================
# User Blocking
# =============================================================================


def _conversation_refused() -> SocialError:
    # One answer for a block and for dms.guests, so it says neither.
    return SocialError(
        ErrorCode.ConversationAccessDenied, "You can't message this user"
    )


async def _blockers_of(
    session: AsyncSession, user_id: int, candidate_ids: List[int]
) -> Set[int]:
    """Which of ``candidate_ids`` have blocked ``user_id``."""
    from txwtf.core.model import UserBlock

    ids = [c for c in set(candidate_ids) if c != user_id]
    if not ids:
        return set()
    rows = (
        await session.exec(
            select(UserBlock.blocker_id).where(
                UserBlock.blocked_id == user_id,
                col(UserBlock.blocker_id).in_(ids),
            )
        )
    ).all()
    return set(rows)


async def may_start_conversation(
    session: AsyncSession, starter_id: int, other_id: int
) -> bool:
    """Whether ``starter_id`` may start a 1:1 conversation with ``other_id``.

    A block stops the blocked user from starting a conversation with the user
    who blocked them, and a guest starts one only with someone whose
    ``dms.guests`` allows it (CALLS_AND_GUESTS.md section 2).
    """
    if await is_blocked(session, other_id, starter_id):
        return False
    starter = await session.get(User, starter_id)
    if starter is not None and starter.is_guest:
        from txwtf.core.call_policy import guests_may_dm

        if not await guests_may_dm(session, other_id):
            return False
    return True


async def blocked_in_conversation(
    session: AsyncSession, conversation_id: int, sender_id: int
) -> bool:
    """Whether the other side of a 1:1 conversation has blocked ``sender_id``.

    Blocks among a group's members don't stop anyone sending there.
    """
    conv = await session.get(Conversation, conversation_id)
    if conv is None or conv.is_group:
        return False
    other = (
        conv.participant_2_id
        if conv.participant_1_id == sender_id
        else conv.participant_1_id
    )
    if other is None:
        return False
    return await is_blocked(session, other, sender_id)


async def block_user(
    session: AsyncSession,
    blocked_id: int,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Block a user. The authenticated user will no longer see posts from the blocked user
    in top-level feeds. Posts in reply threads will show a "blocked" placeholder.

    Args:
        session: Database session (with authenticated user)
        blocked_id: ID of the user to block
        reason: Optional reason for blocking (private, for user's reference)

    Returns:
        Dict with block info
    """
    from txwtf.core.model import UserBlock, User

    authorize_database_session = _get_authorize_database_session()
    get_session_user = _get_session_user()
    await authorize_database_session(session, PermissionCode.SocialFollowCreateAsUser)

    blocker_id = get_session_user(session)

    # Can't block yourself
    if blocker_id == blocked_id:
        raise SocialError(ErrorCode.InvalidInput, "Cannot block yourself")

    # Check that blocked user exists
    stmt = select(User).where(User.id == blocked_id)
    result = await session.exec(stmt)
    blocked_user = result.first()
    if not blocked_user:
        raise SocialError(
            ErrorCode.UserDoesNotExist, f"User {blocked_id} does not exist"
        )

    # Check if already blocked
    stmt = select(UserBlock).where(
        UserBlock.blocker_id == blocker_id,
        UserBlock.blocked_id == blocked_id,
    )
    result = await session.exec(stmt)
    existing = result.first()

    if existing:
        # Already blocked, just return success
        return {
            "status": "blocked",
            "blocker_id": blocker_id,
            "blocked_id": blocked_id,
            "blocked_username": blocked_user.username,
            "already_blocked": True,
        }

    # Create block
    block = UserBlock(
        blocker_id=blocker_id,
        blocked_id=blocked_id,
        reason=reason,
    )
    session.add(block)
    await session.commit()

    return {
        "status": "blocked",
        "blocker_id": blocker_id,
        "blocked_id": blocked_id,
        "blocked_username": blocked_user.username,
        "already_blocked": False,
    }


async def unblock_user(
    session: AsyncSession,
    blocked_id: int,
) -> Dict[str, Any]:
    """
    Unblock a previously blocked user.

    Args:
        session: Database session (with authenticated user)
        blocked_id: ID of the user to unblock

    Returns:
        Dict with unblock status
    """
    from txwtf.core.model import UserBlock

    authorize_database_session = _get_authorize_database_session()
    get_session_user = _get_session_user()
    await authorize_database_session(session, PermissionCode.SocialFollowDeleteAsUser)

    blocker_id = get_session_user(session)

    stmt = select(UserBlock).where(
        UserBlock.blocker_id == blocker_id,
        UserBlock.blocked_id == blocked_id,
    )
    result = await session.exec(stmt)
    block = result.first()

    if not block:
        return {"status": "not_blocked", "unblocked": False, "was_blocked": False}

    await session.delete(block)
    await session.commit()

    return {"status": "unblocked", "unblocked": True, "was_blocked": True}


async def is_blocked(
    session: AsyncSession,
    blocker_id: int,
    blocked_id: int,
) -> bool:
    """
    Check if blocker_id has blocked blocked_id.

    Args:
        session: Database session
        blocker_id: ID of the user who may have blocked
        blocked_id: ID of the user who may be blocked

    Returns:
        True if blocked, False otherwise
    """
    from txwtf.core.model import UserBlock

    stmt = select(UserBlock).where(
        UserBlock.blocker_id == blocker_id,
        UserBlock.blocked_id == blocked_id,
    )
    result = await session.exec(stmt)
    return result.first() is not None


async def get_blocked_users(
    session: AsyncSession,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """
    Get list of users blocked by the authenticated user.

    Args:
        session: Database session (with authenticated user)
        limit: Max number of results
        offset: Pagination offset

    Returns:
        List of blocked user info dicts
    """
    from txwtf.core.model import UserBlock, User

    authorize_database_session = _get_authorize_database_session()
    get_session_user = _get_session_user()
    await authorize_database_session(session, PermissionCode.SocialFollowReadAsUser)

    blocker_id = get_session_user(session)

    stmt = (
        select(UserBlock, User)
        .join(User, UserBlock.blocked_id == User.id)
        .where(UserBlock.blocker_id == blocker_id)
        .order_by(UserBlock.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.exec(stmt)
    rows = result.all()

    return [
        {
            "id": block.id,
            "blocked_id": block.blocked_id,
            "blocked_username": user.username,
            "blocked_name": user.name,
            "blocked_avatar_url": user.avatar_url,
            "reason": block.reason,
            "created_at": block.created_at.isoformat() if block.created_at else None,
        }
        for block, user in rows
    ]


async def get_blocked_user_ids(
    session: AsyncSession,
    user_id: int,
) -> Set[int]:
    """
    Get set of user IDs that the given user has blocked.
    Useful for filtering feeds.

    Args:
        session: Database session
        user_id: ID of the user whose blocks to fetch

    Returns:
        Set of blocked user IDs
    """
    from txwtf.core.model import UserBlock

    stmt = select(UserBlock.blocked_id).where(UserBlock.blocker_id == user_id)
    result = await session.exec(stmt)
    return set(result.all())
