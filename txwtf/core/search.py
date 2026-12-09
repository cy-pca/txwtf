"""Unified local search (see ``docs/roadmap/GLOBAL_SEARCH.md``).

This module implements the *local* half of global search: per-category
queries over this domain's own content. It is composed with the federated
fan-out (``txwtf.core.fed_search``) by the user-facing ``GET /search``
endpoint.

Design constraints honored here:

* **Access control is enforced at the query level.** Anonymous callers only
  ever match public content. Authenticated callers additionally match the
  private content they own or have been granted access to (their own posts,
  posts from users they follow / groups they belong to, their DMs, their
  files and group-shared files). No unauthorized row is ever loaded and
  filtered out in Python.
* **Scope / owner filters narrow, never broaden.** ``scope=mine`` /
  ``owner_user_id`` / ``owner_group_id`` are layered *on top of* the baseline
  access filter, so they can only ever remove results.
* **Portability.** Matching uses ``ILIKE`` (with LIKE-metacharacter escaping)
  so the SQLite CI path and PostgreSQL behave identically. No ``tsvector``
  dependency.
* **Encrypted content stays opaque.** Encrypted DM conversations
  (``Conversation.is_encrypted``) are excluded from the DM index; only
  plaintext ``DirectMessage`` rows the caller participates in are searched.
"""

import html
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import func
from sqlmodel import col, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import (
    Conversation,
    ConversationParticipant,
    Currency,
    DirectMessage,
    DMUnlock,
    Emoji,
    Follow,
    Group,
    GroupAssociation,
    Post,
    PostLink,
    PostUnlock,
    PostVisibility,
    ShortenedUrl,
    Tag,
    User,
    UserFile,
)

MIN_QUERY_LEN = 2
MAX_LIMIT = 50
_AUTOCOMPLETE_LIMIT = 10

# Categories searchable by everyone (including anonymous callers). ``posts``
# returns only public/unlisted content to anonymous callers and additionally
# the caller's accessible private posts when authenticated.
PUBLIC_CATEGORIES = (
    "posts",
    "users",
    "hashtags",
    "currencies",
    "groups",
    "emoji",
)
# Categories only ever returned to authenticated callers. ``links`` is
# authenticated-only: a shortened URL's destination is only ever surfaced to
# the caller who created it or via a post the caller may see (see
# ``_search_links``), so anonymous callers must not run it at all.
PROTECTED_CATEGORIES = ("files", "dms", "links")
ALL_CATEGORIES = PUBLIC_CATEGORIES + PROTECTED_CATEGORIES


@dataclass
class SearchActor:
    """The identity performing a search, with pre-resolved access sets."""

    user_id: Optional[int] = None
    is_authenticated: bool = False
    group_ids: Set[int] = field(default_factory=set)
    following_ids: Set[int] = field(default_factory=set)


@dataclass
class SearchFilters:
    """Normalized search request parameters."""

    query: str
    categories: Optional[List[str]] = None
    scope: str = "all"
    owner_user_id: Optional[int] = None
    owner_group_id: Optional[int] = None
    visibility: Optional[str] = None
    date_from: Optional[datetime] = None
    date_to: Optional[datetime] = None
    sort: str = "relevance"
    limit: int = 10
    offset: int = 0
    autocomplete: bool = False
    mine: bool = False


async def resolve_actor(session: AsyncSession, user_id: Optional[int]) -> SearchActor:
    """Load the group memberships and following set for the search actor."""
    if user_id is None:
        return SearchActor()
    group_ids = set(
        (
            await session.exec(
                select(GroupAssociation.group_id).where(
                    GroupAssociation.user_id == user_id
                )
            )
        ).all()
    )
    following_ids = set(
        (
            await session.exec(
                select(Follow.following_id).where(Follow.follower_id == user_id)
            )
        ).all()
    )
    return SearchActor(
        user_id=user_id,
        is_authenticated=True,
        group_ids=group_ids,
        following_ids=following_ids,
    )


def _like_escape(value: str) -> str:
    """Escape LIKE metacharacters so a query term matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _pattern(query: str) -> str:
    return f"%{_like_escape(query)}%"


def _highlight(text: Optional[str], query: str, max_len: int = 160) -> Optional[str]:
    """Build an HTML-escaped snippet with the matched term wrapped in ``<mark>``.

    The text is HTML-escaped *before* the ``<mark>`` tags are inserted, so the
    snippet is safe to render and never emits caller-controlled markup.
    """
    if not text:
        return None
    low = text.lower()
    idx = low.find(query.lower())
    if idx == -1:
        clipped = text[:max_len]
        return html.escape(clipped) + ("\u2026" if len(text) > max_len else "")
    qlen = len(query)
    start = max(0, idx - max_len // 3)
    end = min(len(text), idx + qlen + max_len // 2)
    prefix = "\u2026" if start > 0 else ""
    suffix = "\u2026" if end < len(text) else ""
    before = html.escape(text[start:idx])
    match = html.escape(text[idx : idx + qlen])
    after = html.escape(text[idx + qlen : end])
    return f"{prefix}{before}<mark>{match}</mark>{after}{suffix}"


def _post_access(actor: SearchActor):
    """Return the visibility clause for posts the actor may see."""
    public = col(Post.visibility).in_([PostVisibility.PUBLIC, PostVisibility.UNLISTED])
    if not actor.is_authenticated:
        return public
    clauses = [public, Post.user_id == actor.user_id]
    if actor.following_ids:
        clauses.append(
            (Post.visibility == PostVisibility.FOLLOWERS)
            & col(Post.user_id).in_(actor.following_ids)
        )
    if actor.group_ids:
        clauses.append(
            (Post.visibility == PostVisibility.GROUP)
            & col(Post.visible_to_group_id).in_(actor.group_ids)
        )
    return or_(*clauses)


def _post_unlocked(actor: SearchActor):
    """Return the clause for posts whose text the actor may read: free posts,
    and paid posts the actor wrote or has unlocked (the paid-content lock)."""
    free = Post.is_paid_content == False  # noqa: E712
    if not actor.is_authenticated:
        return free
    bought = select(PostUnlock.post_id).where(PostUnlock.user_id == actor.user_id)
    return or_(free, Post.user_id == actor.user_id, col(Post.id).in_(bought))


def _dm_unlocked(actor: SearchActor):
    """Return the clause for direct messages whose text the actor may read:
    free messages, and paid ones the actor sent or has unlocked."""
    bought = select(DMUnlock.direct_message_id).where(DMUnlock.user_id == actor.user_id)
    return or_(
        DirectMessage.is_paid_content == False,  # noqa: E712
        DirectMessage.sender_id == actor.user_id,
        col(DirectMessage.id).in_(bought),
    )


def _file_access(actor: SearchActor):
    """Return the access clause for files the actor may see."""
    clauses = [
        (UserFile.is_global == True) & (UserFile.is_private == False)
    ]  # noqa: E712
    if actor.is_authenticated:
        clauses.append(UserFile.user_id == actor.user_id)
        if actor.group_ids:
            clauses.append(col(UserFile.shared_with_group_id).in_(actor.group_ids))
    return or_(*clauses)


async def _count(session: AsyncSession, model, conds) -> int:
    stmt = select(func.count()).select_from(model).where(*conds)
    return int((await session.exec(stmt)).one())


def _limit(filters: SearchFilters) -> int:
    if filters.autocomplete:
        return min(filters.limit, _AUTOCOMPLETE_LIMIT)
    return min(filters.limit, MAX_LIMIT)


async def _page(session: AsyncSession, stmt, filters: SearchFilters):
    return (
        await session.exec(stmt.limit(_limit(filters)).offset(filters.offset))
    ).all()


def _visibility_value(vis) -> Optional[str]:
    return vis.value if hasattr(vis, "value") else vis


async def _search_posts(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        Post.deleted == False,  # noqa: E712
        _post_access(actor),
        _post_unlocked(actor),
        col(Post.content).ilike(pat, escape="\\"),
    ]
    if filters.visibility:
        try:
            conds.append(Post.visibility == PostVisibility(filters.visibility.lower()))
        except ValueError:
            pass
    if filters.mine and actor.user_id is not None:
        conds.append(Post.user_id == actor.user_id)
    if filters.owner_user_id is not None:
        conds.append(Post.user_id == filters.owner_user_id)
    if filters.owner_group_id is not None:
        conds.append(Post.visible_to_group_id == filters.owner_group_id)
    if filters.date_from is not None:
        conds.append(Post.created_at >= filters.date_from)
    if filters.date_to is not None:
        conds.append(Post.created_at <= filters.date_to)

    order = (
        col(Post.like_count).desc()
        if filters.sort == "popular"
        else col(Post.created_at).desc()
    )
    total = await _count(session, Post, conds)
    rows = await _page(session, select(Post).where(*conds).order_by(order), filters)

    authors: Dict[int, User] = {}
    if rows:
        uids = {r.user_id for r in rows}
        users = (await session.exec(select(User).where(col(User.id).in_(uids)))).all()
        authors = {u.id: u for u in users}

    items = []
    for p in rows:
        a = authors.get(p.user_id)
        items.append(
            {
                "id": p.id,
                "type": "post",
                "title": None,
                "snippet": _highlight(p.content, filters.query),
                "author": (
                    {
                        "id": a.id,
                        "username": a.username,
                        "avatar_url": a.avatar_url,
                    }
                    if a
                    else {"id": p.user_id}
                ),
                "visibility": _visibility_value(p.visibility),
                "created_at": p.created_at.isoformat() if p.created_at else None,
                "url": f"/app/post/{p.id}",
            }
        )
    return {"items": items, "total": total}


async def _search_users(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        User.enabled == True,  # noqa: E712
        or_(
            col(User.username).ilike(pat, escape="\\"),
            col(User.name).ilike(pat, escape="\\"),
            col(User.description).ilike(pat, escape="\\"),
        ),
    ]
    if filters.mine and actor.user_id is not None:
        conds.append(User.id == actor.user_id)
    if filters.owner_user_id is not None:
        conds.append(User.id == filters.owner_user_id)

    order = (
        col(User.post_count).desc()
        if filters.sort == "popular"
        else col(User.id).desc()
    )
    total = await _count(session, User, conds)
    rows = await _page(session, select(User).where(*conds).order_by(order), filters)
    items = [
        {
            "id": u.id,
            "type": "user",
            "title": u.username,
            "snippet": _highlight(u.description or u.name, filters.query),
            "avatar_url": u.avatar_url,
            "url": f"/app/profile/{u.id}",
        }
        for u in rows
    ]
    return {"items": items, "total": total}


async def _search_hashtags(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        or_(
            col(Tag.name).ilike(pat, escape="\\"),
            col(Tag.slug).ilike(pat, escape="\\"),
            col(Tag.description).ilike(pat, escape="\\"),
        )
    ]
    if filters.mine and actor.user_id is not None:
        conds.append(Tag.owner_user_id == actor.user_id)
    if filters.owner_user_id is not None:
        conds.append(Tag.owner_user_id == filters.owner_user_id)
    if filters.owner_group_id is not None:
        conds.append(Tag.owner_group_id == filters.owner_group_id)

    order = (
        col(Tag.post_count).desc()
        if filters.sort in ("popular", "relevance")
        else col(Tag.created_at).desc()
    )
    total = await _count(session, Tag, conds)
    rows = await _page(session, select(Tag).where(*conds).order_by(order), filters)
    items = [
        {
            "id": t.id,
            "type": "hashtag",
            "title": f"#{t.name}",
            "snippet": _highlight(t.description, filters.query),
            "post_count": t.post_count,
            "url": f"/app/hashtag/{t.slug}",
        }
        for t in rows
    ]
    return {"items": items, "total": total}


async def _search_currencies(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        or_(
            col(Currency.symbol).ilike(pat, escape="\\"),
            col(Currency.description).ilike(pat, escape="\\"),
        )
    ]
    order = col(Currency.symbol).asc()
    total = await _count(session, Currency, conds)
    rows = await _page(session, select(Currency).where(*conds).order_by(order), filters)
    items = [
        {
            "id": c.id,
            "type": "currency",
            "title": c.symbol,
            "snippet": _highlight(c.description, filters.query),
            "url": f"/app/markets?currency={c.symbol}",
        }
        for c in rows
    ]
    return {"items": items, "total": total}


async def _search_groups(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        or_(
            col(Group.name).ilike(pat, escape="\\"),
            col(Group.desc).ilike(pat, escape="\\"),
        )
    ]
    if filters.mine and actor.group_ids:
        conds.append(col(Group.id).in_(actor.group_ids))
    elif filters.mine:
        conds.append(Group.id == None)  # noqa: E711  (no memberships -> no results)
    if filters.owner_group_id is not None:
        conds.append(Group.id == filters.owner_group_id)

    order = col(Group.name).asc()
    total = await _count(session, Group, conds)
    rows = await _page(session, select(Group).where(*conds).order_by(order), filters)
    items = [
        {
            "id": g.id,
            "type": "group",
            "title": g.name,
            "snippet": _highlight(g.desc, filters.query),
            "url": f"/app/group/{g.id}",
        }
        for g in rows
    ]
    return {"items": items, "total": total}


async def _search_emoji(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        or_(
            col(Emoji.name).ilike(pat, escape="\\"),
            col(Emoji.shortcode).ilike(pat, escape="\\"),
            col(Emoji.description).ilike(pat, escape="\\"),
        )
    ]
    order = col(Emoji.name).asc()
    total = await _count(session, Emoji, conds)
    rows = await _page(session, select(Emoji).where(*conds).order_by(order), filters)
    items = [
        {
            "id": e.id,
            "type": "emoji",
            "title": e.name,
            "shortcode": e.shortcode,
            "snippet": _highlight(e.description, filters.query),
            "url": e.url,
        }
        for e in rows
    ]
    return {"items": items, "total": total}


def _link_access(actor: SearchActor):
    """Return the access clause for shortened links the actor may see.

    A shortened URL exposes its (potentially private) destination. It is only
    visible to the actor when either:

    * the actor created it (``ShortenedUrl.user_id``); or
    * it is attached (via ``PostLink``) to at least one post the actor may see
      -- i.e. a public/unlisted post, the actor's own post, a followers-only
      post from someone the actor follows, or a group post in the actor's
      groups (the same clause used for post search) -- and may read, so a
      locked paid post's links stay hidden like its link previews.

    Links that only ever appeared in DMs are never ``ShortenedUrl`` rows tied to
    a visible post, so they are excluded for everyone but their creator. This
    keeps private-post and DM link destinations from leaking to other callers.
    """
    # Shortened URLs reachable through a post the actor may see.
    visible_via_post = (
        select(PostLink.shortened_url_id)
        .join(Post, col(Post.id) == PostLink.post_id)
        .where(
            Post.deleted == False,  # noqa: E712
            _post_access(actor),
            _post_unlocked(actor),
        )
    )
    clauses = [col(ShortenedUrl.id).in_(visible_via_post)]
    if actor.user_id is not None:
        clauses.append(ShortenedUrl.user_id == actor.user_id)
    return or_(*clauses)


async def _search_links(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    # ``links`` is a protected category (see PROTECTED_CATEGORIES); an
    # unauthenticated actor must never reach here, but guard defensively so a
    # future wiring change can't silently expose link destinations.
    if not actor.is_authenticated:
        return {"items": [], "total": 0}

    pat = _pattern(filters.query)
    conds = [
        ShortenedUrl.enabled == True,  # noqa: E712
        _link_access(actor),
        or_(
            col(ShortenedUrl.original_url).ilike(pat, escape="\\"),
            col(ShortenedUrl.og_title).ilike(pat, escape="\\"),
            col(ShortenedUrl.og_description).ilike(pat, escape="\\"),
            col(ShortenedUrl.domain).ilike(pat, escape="\\"),
            col(ShortenedUrl.short_code).ilike(pat, escape="\\"),
        ),
    ]
    if filters.mine and actor.user_id is not None:
        conds.append(ShortenedUrl.user_id == actor.user_id)
    if filters.owner_user_id is not None:
        conds.append(ShortenedUrl.user_id == filters.owner_user_id)

    order = col(ShortenedUrl.click_count).desc()
    total = await _count(session, ShortenedUrl, conds)
    rows = await _page(
        session, select(ShortenedUrl).where(*conds).order_by(order), filters
    )
    items = [
        {
            "id": s.id,
            "type": "link",
            "title": s.og_title or s.domain or s.short_code,
            "snippet": _highlight(s.og_description or s.original_url, filters.query),
            "url": s.original_url,
        }
        for s in rows
    ]
    return {"items": items, "total": total}


async def _search_files(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    pat = _pattern(filters.query)
    conds = [
        _file_access(actor),
        or_(
            col(UserFile.original_name).ilike(pat, escape="\\"),
            col(UserFile.description).ilike(pat, escape="\\"),
            col(UserFile.alt_text).ilike(pat, escape="\\"),
        ),
    ]
    if filters.mine and actor.user_id is not None:
        conds.append(UserFile.user_id == actor.user_id)
    if filters.owner_user_id is not None:
        conds.append(UserFile.user_id == filters.owner_user_id)
    if filters.owner_group_id is not None:
        conds.append(UserFile.shared_with_group_id == filters.owner_group_id)

    order = col(UserFile.id).desc()
    total = await _count(session, UserFile, conds)
    rows = await _page(session, select(UserFile).where(*conds).order_by(order), filters)
    items = [
        {
            "id": uf.id,
            "type": "file",
            "title": uf.original_name,
            "snippet": _highlight(uf.description or uf.alt_text, filters.query),
            "mime_type": uf.mime_type,
            "url": f"/app/media/{uf.id}",
        }
        for uf in rows
    ]
    return {"items": items, "total": total}


async def _search_dms(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Any]:
    # Only participants may search a conversation. Encrypted conversations are
    # excluded entirely (their plaintext history is hidden by design).
    my_convos = select(ConversationParticipant.conversation_id).where(
        ConversationParticipant.user_id == actor.user_id,
        ConversationParticipant.left_at == None,  # noqa: E711
    )
    encrypted_convos = select(Conversation.id).where(
        Conversation.is_encrypted == True  # noqa: E712
    )
    pat = _pattern(filters.query)
    conds = [
        col(DirectMessage.conversation_id).in_(my_convos),
        ~col(DirectMessage.conversation_id).in_(encrypted_convos),
        DirectMessage.deleted == False,  # noqa: E712
        _dm_unlocked(actor),
        col(DirectMessage.content).ilike(pat, escape="\\"),
    ]
    if filters.mine and actor.user_id is not None:
        conds.append(DirectMessage.sender_id == actor.user_id)
    if filters.owner_user_id is not None:
        conds.append(DirectMessage.sender_id == filters.owner_user_id)
    if filters.date_from is not None:
        conds.append(DirectMessage.created_at >= filters.date_from)
    if filters.date_to is not None:
        conds.append(DirectMessage.created_at <= filters.date_to)

    order = col(DirectMessage.created_at).desc()
    total = await _count(session, DirectMessage, conds)
    rows = await _page(
        session, select(DirectMessage).where(*conds).order_by(order), filters
    )

    senders: Dict[int, User] = {}
    if rows:
        sids = {r.sender_id for r in rows}
        users = (await session.exec(select(User).where(col(User.id).in_(sids)))).all()
        senders = {u.id: u for u in users}

    items = []
    for m in rows:
        sender = senders.get(m.sender_id)
        items.append(
            {
                "id": m.id,
                "type": "direct_message",
                "title": "Direct message",
                "snippet": _highlight(m.content, filters.query),
                "author": (
                    {
                        "id": sender.id,
                        "username": sender.username,
                        "avatar_url": sender.avatar_url,
                    }
                    if sender
                    else {"id": m.sender_id}
                ),
                "conversation_id": m.conversation_id,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "url": f"/app/messages/{m.conversation_id}?message={m.id}",
            }
        )
    return {"items": items, "total": total}


_CATEGORY_FUNCS = {
    "posts": _search_posts,
    "users": _search_users,
    "hashtags": _search_hashtags,
    "currencies": _search_currencies,
    "groups": _search_groups,
    "emoji": _search_emoji,
    "links": _search_links,
    "files": _search_files,
    "dms": _search_dms,
}


def resolve_categories(requested: Optional[List[str]], actor: SearchActor) -> List[str]:
    """Return the ordered, access-filtered category list to run.

    Unknown categories are dropped. Protected categories are silently dropped
    for anonymous callers so no access-controlled category is ever executed
    without an authenticated actor.
    """
    wanted = requested or list(ALL_CATEGORIES)
    out = []
    for cat in wanted:
        cat = cat.strip()
        if cat not in ALL_CATEGORIES:
            continue
        if cat in PROTECTED_CATEGORIES and not actor.is_authenticated:
            continue
        if cat not in out:
            out.append(cat)
    return out


async def search_local(
    session: AsyncSession, filters: SearchFilters, actor: SearchActor
) -> Dict[str, Dict[str, Any]]:
    """Run every requested, access-permitted category and return their results.

    The returned mapping is ``{category: {"items": [...], "total": N}}``.
    """
    results: Dict[str, Dict[str, Any]] = {}
    for cat in resolve_categories(filters.categories, actor):
        results[cat] = await _CATEGORY_FUNCS[cat](session, filters, actor)
    return results
