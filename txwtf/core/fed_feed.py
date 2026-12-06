"""Federated feed: peer subscriptions, pull sync and the federated timeline.

Public posts travel between peered domains in three ways
(docs/FEDERATION.md#subscriptions-and-the-federated-timeline):

- **Subscriptions.** A domain pushes an activity only to peers that hold a
  subscription with it (:func:`txwtf.core.propagation.select_relay_targets`).
  :func:`subscribe_to_peer` makes the signed ``POST /federation/subscribe``
  that creates one on the peer. It runs when an admin activates a peer and,
  until the peer accepts it, on every tick of the sync job, because peering
  is set up on both sides at different times and the first attempt is often
  refused by a peer that has not registered us yet.
- **Pull (anti-entropy).** :func:`pull_from_peer` asks a peer for the post
  and reply Object-IDs it has received since our last watermark, fetches the
  ones we have not seen, and runs each through the normal inbound pipeline.
  It backfills a new peer and covers pushes lost to an outage.
- **Edits and deletes.** :func:`federate_post_update` and
  :func:`federate_post_delete` send ``Update`` / ``Delete`` activities that
  name the original ``Create`` by its Object-ID, which the receiver applies
  with the origin-authority check in :mod:`txwtf.core.fed_cache`.

Received posts stay in :class:`~txwtf.core.model.FederatedObject` (the
cache); :func:`list_federated_posts` reads the public ones from active peers
for the federated timeline. Remote HTML is never served: the body is
re-rendered here from the plain ``content`` with the local sanitizer.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx
from sqlalchemy import or_
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core import trust
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedObject,
    FederatedPeer,
    FederatedPeerStatus,
    FederationPeeringPolicy,
)

logger = logging.getLogger(__name__)

# Object types the feed exchanges. Update/Delete activities on a post carry
# the post's type, so pulling these types also pulls edits and deletes.
FEED_TYPES = ("post", "reply")

# Pull sizing: one page per anti-entropy request, a few pages per tick so one
# busy peer cannot hold the job.
PULL_PAGE_SIZE = 200
PULL_MAX_PAGES = 5
# The anti-entropy watermark is a received_at timestamp, and some databases
# keep that to whole seconds, so each pull re-reads this much before it.
# Re-listed objects are already in the seen-set and cost one lookup each.
PULL_OVERLAP_SECONDS = 10

# A confirmed subscription is refreshed this often, which also repairs one
# the peer dropped (a reset database, an admin edit on their side).
RESUBSCRIBE_AFTER = timedelta(hours=24)

# Namespace for deterministic post Object-IDs (see post_object_id).
_POST_ID_NAMESPACE = uuid.UUID("5d0b7c1e-8a0e-4f43-9d0c-2f8e3b1a6c47")

# Injectable transport so tests can route sync traffic over an in-process
# mesh. Signature: ``async (method, url, headers, body) -> (status, json)``.
SyncTransport = Callable[
    [str, str, Dict[str, str], Optional[bytes]], Awaitable[Tuple[int, Any]]
]
_sync_transport: Optional[SyncTransport] = None


def set_sync_transport(fn: Optional[SyncTransport]) -> None:
    """Install (or clear) the transport used for subscribe and pull calls."""
    global _sync_transport
    _sync_transport = fn


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _http_send(
    method: str, url: str, headers: Dict[str, str], body: Optional[bytes]
) -> Tuple[int, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.request(method, url, headers=headers, content=body)
    try:
        data = resp.json()
    except ValueError:
        data = None
    return resp.status_code, data


async def _send(
    method: str, url: str, headers: Dict[str, str], body: Optional[bytes] = None
) -> Tuple[int, Any]:
    fn = _sync_transport or _http_send
    return await fn(method, url, headers, body)


async def _signed_headers(
    session: AsyncSession, method: str, path: str, raw: bytes = b""
) -> Dict[str, str]:
    local_domain = await fed.get_local_domain(session)
    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    return fed.sign_request(
        method,
        path,
        private_key,
        key_id,
        body_sha256=fed.body_sha256_hex(raw) if raw else "",
    )


def _set_sync_error(peer: FederatedPeer, stage: str, error: Optional[str]) -> None:
    """Record (or clear, with ``error=None``) one stage's failure in
    ``last_sync_error`` without dropping the other stage's, e.g.
    ``"subscribe: HTTP 404; pull: anti-entropy HTTP 404"``. A stage that
    worked also clears an admin-time discovery failure, since it shows the
    peer's URL and key are usable."""
    stale = (stage + ":",) if error else (stage + ":", "discovery:")
    parts = [
        p
        for p in (peer.last_sync_error or "").split("; ")
        if p and not p.startswith(stale)
    ]
    if error:
        parts.append(f"{stage}: {error}")
    peer.last_sync_error = "; ".join(parts) or None


def _base(peer: FederatedPeer) -> str:
    return (peer.federation_base_url or "").rstrip("/")


# ---------------------------------------------------------------------------
# Which peers we exchange feeds with
# ---------------------------------------------------------------------------


def can_pull(peer: FederatedPeer) -> bool:
    """Whether we may pull from ``peer``: active, not suspended, above the
    trust floor, with a key and a federation URL."""
    return bool(
        peer.status == FederatedPeerStatus.ACTIVE
        and peer.peering_policy != FederationPeeringPolicy.SUSPENDED
        and peer.public_key
        and peer.federation_base_url
        and trust.passes_trust_gate(peer.effective_trust)
    )


def wants_push(peer: FederatedPeer) -> bool:
    """Whether we ask ``peer`` to push to us. ``pull-only`` peers are only
    fetched from, so we do not subscribe with them."""
    return can_pull(peer) and peer.peering_policy == FederationPeeringPolicy.PUSH_PULL


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def subscription_due(peer: FederatedPeer, now: Optional[datetime] = None) -> bool:
    """Whether the sync job should (re)send our subscription to ``peer``."""
    if not wants_push(peer):
        return False
    subscribed = _aware(peer.subscribed_at)
    if subscribed is None:
        return True
    return (now or _now()) - subscribed >= RESUBSCRIBE_AFTER


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------


async def subscribe_to_peer(
    session: AsyncSession,
    peer: FederatedPeer,
    *,
    active: bool = True,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Ask ``peer`` to push our feed categories to us (``active=False``
    withdraws the subscription).

    Signs ``POST /federation/subscribe`` with this domain's key. The peer
    accepts it only if it has registered us as an active peer above its trust
    floor. The outcome is recorded on the peer row (``subscribed_at``,
    ``last_sync_error``); it never raises for a transport or HTTP failure.
    """
    result: Dict[str, Any] = {"peer": peer.domain, "active": active, "ok": False}
    if not peer.federation_base_url:
        result["error"] = "peer has no federation_base_url"
    else:
        body = {"categories": peer.subscribed_categories, "active": active}
        raw = fed._canonical_bytes(body)
        try:
            headers = await _signed_headers(
                session, "POST", "/federation/subscribe", raw
            )
            headers["content-type"] = "application/json"
            status, data = await _send("POST", _base(peer) + "/subscribe", headers, raw)
            result["status_code"] = status
            if 200 <= status < 300:
                result["ok"] = True
                if isinstance(data, dict):
                    result["categories"] = data.get("categories")
            else:
                detail = data.get("detail") if isinstance(data, dict) else None
                result["error"] = f"HTTP {status}" + (f": {detail}" if detail else "")
        except Exception as exc:  # noqa: BLE001 - unreachable peer
            result["error"] = str(exc) or exc.__class__.__name__

    if result["ok"]:
        peer.subscribed_at = _now() if active else None
        _set_sync_error(peer, "subscribe", None)
    else:
        if active:
            peer.subscribed_at = None
        _set_sync_error(peer, "subscribe", result.get("error"))
    session.add(peer)
    if do_commit:
        await session.commit()
    return result


# ---------------------------------------------------------------------------
# Pull (anti-entropy)
# ---------------------------------------------------------------------------


def _object_type(object_id: str) -> Optional[str]:
    parts = (object_id or "").split("/")
    return parts[1].lower() if len(parts) >= 3 else None


def _later(a: Optional[str], b: Optional[str]) -> bool:
    """Whether watermark ``a`` is after ``b`` (unparseable counts as not)."""
    da, db = prop._parse_dt(a), prop._parse_dt(b)
    if da is None:
        return False
    return db is None or da > db


async def _fetch_object(
    session: AsyncSession, peer: FederatedPeer, object_id: str
) -> Optional[Dict[str, Any]]:
    headers = await _signed_headers(session, "GET", f"/federation/object/{object_id}")
    status, data = await _send("GET", _base(peer) + f"/object/{object_id}", headers)
    if status != 200 or not isinstance(data, dict):
        return None
    return data


async def pull_from_peer(
    session: AsyncSession,
    peer: FederatedPeer,
    *,
    max_pages: int = PULL_MAX_PAGES,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Fetch the posts, replies, edits and deletes ``peer`` has that we lack.

    Pages through the peer's ``GET /federation/anti-entropy`` from our stored
    watermark, fetches each unseen object with ``GET /federation/object`` and
    applies it through :func:`propagation.process_inbound`, so a pulled
    object passes the same signature, trust and origin-authority checks as a
    pushed one. Never raises for a transport failure; it is recorded in
    ``last_sync_error``.
    """
    summary: Dict[str, Any] = {
        "peer": peer.domain,
        "listed": 0,
        "fetched": 0,
        "accepted": 0,
        "rejected": 0,
        "failed": 0,
    }
    local_domain = await fed.get_local_domain(session)
    since = peer.pull_watermark
    error: Optional[str] = None

    for page in range(max(1, int(max_pages))):
        params: Dict[str, Any] = {
            "types": ",".join(FEED_TYPES),
            "limit": PULL_PAGE_SIZE,
        }
        query_since = since
        if page == 0 and since:
            dt = prop._parse_dt(since)
            if dt is not None:
                query_since = (dt - timedelta(seconds=PULL_OVERLAP_SECONDS)).isoformat()
        if query_since:
            params["since"] = query_since
        try:
            headers = await _signed_headers(session, "GET", "/federation/anti-entropy")
            status, data = await _send(
                "GET",
                _base(peer) + "/anti-entropy?" + urlencode(params),
                headers,
            )
        except Exception as exc:  # noqa: BLE001 - unreachable peer
            error = str(exc) or exc.__class__.__name__
            break
        if status != 200 or not isinstance(data, dict):
            detail = data.get("detail") if isinstance(data, dict) else None
            error = f"anti-entropy HTTP {status}" + (f": {detail}" if detail else "")
            break

        object_ids = [o for o in (data.get("object_ids") or []) if isinstance(o, str)]
        summary["listed"] += len(object_ids)
        for object_id in object_ids:
            # Older peers ignore ``types``; the type is the Object-ID's second
            # segment, so filter here as well.
            if _object_type(object_id) not in FEED_TYPES:
                continue
            if await prop.seen_object(session, object_id):
                continue
            try:
                envelope = await _fetch_object(session, peer, object_id)
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "Pull of %s from %s failed: %s", object_id, peer.domain, exc
                )
                envelope = None
            if envelope is None or envelope.get("object_id") != object_id:
                summary["failed"] += 1
                continue
            summary["fetched"] += 1
            try:
                res = await prop.process_inbound(
                    session, envelope, local_domain=local_domain
                )
                if res.get("status") == "accepted":
                    summary["accepted"] += 1
            except FederationError as exc:
                summary["rejected"] += 1
                logger.info(
                    "Pulled object %s from %s rejected: %s",
                    object_id,
                    peer.domain,
                    exc.args[1] if len(exc.args) > 1 else exc,
                )
            except Exception:  # noqa: BLE001 - e.g. a concurrent push won
                await session.rollback()
                await session.refresh(peer)
                summary["failed"] += 1
                logger.exception("Applying pulled object %s failed", object_id)

        watermark = data.get("watermark")
        if isinstance(watermark, str) and _later(watermark, since):
            since = watermark
        if len(object_ids) < PULL_PAGE_SIZE:
            break

    peer.pull_watermark = since
    peer.last_pulled_at = _now()
    _set_sync_error(peer, "pull", error)
    if error:
        summary["error"] = error
    session.add(peer)
    if do_commit:
        await session.commit()
    return summary


async def sync_peer(
    session: AsyncSession, peer: FederatedPeer, *, force_subscribe: bool = False
) -> Dict[str, Any]:
    """Subscribe to ``peer`` when due (or forced), then pull from it."""
    out: Dict[str, Any] = {"peer": peer.domain}
    if not can_pull(peer):
        out["skipped"] = "peer is not active, trusted and reachable"
        return out
    if wants_push(peer) and (force_subscribe or subscription_due(peer)):
        out["subscribe"] = await subscribe_to_peer(session, peer)
    out["pull"] = await pull_from_peer(session, peer)
    return out


async def sync_all_peers(session: AsyncSession) -> Dict[str, Any]:
    """One sync tick: subscribe where due and pull from every eligible peer."""
    peers = await fed.list_peers(session, status=FederatedPeerStatus.ACTIVE)
    results = []
    for peer in peers:
        if not can_pull(peer):
            continue
        try:
            results.append(await sync_peer(session, peer))
        except Exception:  # noqa: BLE001 - one peer must not stop the rest
            logger.exception("Federation sync with %s failed", peer.domain)
            await session.rollback()
    return {
        "peers": len(results),
        "subscribed": sum(
            1 for r in results if (r.get("subscribe") or {}).get("ok") is True
        ),
        "accepted": sum((r.get("pull") or {}).get("accepted", 0) for r in results),
        "results": results,
    }


async def on_peer_changed(
    session: AsyncSession, peer: FederatedPeer, *, was_active: bool
) -> Optional[Dict[str, Any]]:
    """Best-effort follow-up to an admin change of ``peer``.

    A peer that is (now) one we want pushes from is subscribed at once; one
    that stopped being active gets its subscription withdrawn. Failures are
    recorded on the peer and retried by the sync job.
    """
    try:
        if not await fed.is_federation_enabled(session):
            return None
        if wants_push(peer):
            return await subscribe_to_peer(session, peer)
        if was_active and peer.status != FederatedPeerStatus.ACTIVE:
            return await subscribe_to_peer(session, peer, active=False)
    except Exception:  # noqa: BLE001 - admin action already succeeded
        logger.exception("Subscription update for %s failed", peer.domain)
    return None


# ---------------------------------------------------------------------------
# Outbound edits and deletes of local posts
# ---------------------------------------------------------------------------


def post_object_uuid(post: Any) -> str:
    """Deterministic Object-ID suffix of a local post's ``Create``.

    Derived from the post id and creation time, so an edit or delete can name
    the original without a lookup table, and a post id reused after a
    database reset still gets a new Object-ID.
    """
    created = _aware(getattr(post, "created_at", None))
    stamp = created.isoformat() if created is not None else ""
    return str(uuid.uuid5(_POST_ID_NAMESPACE, f"{post.id}:{stamp}"))


async def find_post_object(
    session: AsyncSession, post: Any
) -> Optional[FederatedObject]:
    """The local ``Create`` object a post was federated as, if any."""
    local_domain = await fed.get_local_domain(session)
    suffix = post_object_uuid(post)
    ids = [fed.make_object_id(local_domain, t, suffix) for t in FEED_TYPES]
    obj = (
        await session.exec(
            select(FederatedObject).where(FederatedObject.object_id.in_(ids))
        )
    ).first()
    if obj is not None:
        return obj
    # Posts federated before Object-IDs were deterministic carry random ids;
    # find them by the post id in their payload.
    rows = (
        await session.exec(
            select(FederatedObject).where(
                FederatedObject.is_local == True,  # noqa: E712
                FederatedObject.activity == "Create",
                FederatedObject.obj_type.in_(list(FEED_TYPES)),
                FederatedObject.payload.like(f'%"post_id": {int(post.id)},%'),
            )
        )
    ).all()
    for row in rows:
        try:
            if json.loads(row.payload or "{}").get("post_id") == post.id:
                return row
        except ValueError:
            continue
    return None


def post_payload(post: Any) -> Dict[str, Any]:
    """The payload a post is federated with (``Create`` and ``Update``)."""
    return {
        "post_id": post.id,
        "content": post.content,
        "content_html": post.content_html,
        "reply_to_id": post.reply_to_id,
        "created_at": (post.created_at.isoformat() if post.created_at else None),
    }


async def _actor_for(session: AsyncSession, user_id: int) -> str:
    from txwtf.core.model import User

    local_domain = await fed.get_local_domain(session)
    author = await session.get(User, user_id)
    name = author.username if author is not None else "unknown"
    return f"{name}@{local_domain}"


async def federate_post_update(session: AsyncSession, post: Any) -> bool:
    """Send an ``Update`` for an edited post that was federated. Best-effort."""
    try:
        if not await fed.is_federation_enabled(session):
            return False
        target = await find_post_object(session, post)
        if target is None:
            return False
        from txwtf.core import fed_outbound

        payload = post_payload(post)
        payload["edited_at"] = _now().isoformat()
        await fed_outbound.enqueue_activity(
            session,
            activity="Update",
            obj_type=target.obj_type,
            actor=await _actor_for(session, post.user_id),
            payload=payload,
            ref=target.object_id,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - never break the local edit
        logger.warning("Federating edit of post %s failed: %s", post.id, exc)
        return False


async def federate_post_delete(session: AsyncSession, post: Any) -> bool:
    """Send a ``Delete`` for a removed post that was federated, and stop
    serving its body to peers. Best-effort."""
    try:
        target = await find_post_object(session, post)
        if target is None:
            return False
        # Peers that pull later get 404 for the body and the Delete below.
        target.is_deleted = True
        target.payload = None
        target.envelope = None
        session.add(target)
        await session.commit()
        if not await fed.is_federation_enabled(session):
            return False
        from txwtf.core import fed_outbound

        await fed_outbound.enqueue_activity(
            session,
            activity="Delete",
            obj_type=target.obj_type,
            actor=await _actor_for(session, post.user_id),
            payload={"post_id": post.id, "target": target.object_id},
            ref=target.object_id,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - never break the local delete
        logger.warning("Federating delete of post %s failed: %s", post.id, exc)
        return False


async def apply_earlier_delete(
    session: AsyncSession, obj: FederatedObject, *, do_commit: bool = False
) -> bool:
    """Tombstone a just-received ``Create`` whose origin ``Delete`` arrived
    first (a pull can see them in either order)."""
    if obj.is_local or obj.activity != "Create":
        return False
    delete = (
        await session.exec(
            select(FederatedObject).where(
                FederatedObject.ref == obj.object_id,
                FederatedObject.activity == "Delete",
                FederatedObject.origin_domain == obj.origin_domain,
            )
        )
    ).first()
    if delete is None:
        return False
    obj.is_deleted = True
    obj.payload = None
    session.add(obj)
    if do_commit:
        await session.commit()
    return True


# ---------------------------------------------------------------------------
# The federated timeline
# ---------------------------------------------------------------------------

_PUBLIC_AUDIENCE = json.dumps(["public"])


def encode_cursor(obj: FederatedObject) -> str:
    stamp = _aware(obj.origin_created_at or obj.received_at)
    return f"{stamp.isoformat() if stamp else ''}|{obj.id}"


def _decode_cursor(cursor: Optional[str]) -> Optional[Tuple[datetime, int]]:
    if not cursor or "|" not in cursor:
        return None
    stamp, _, ident = cursor.rpartition("|")
    dt = prop._parse_dt(stamp)
    try:
        return (dt, int(ident)) if dt is not None else None
    except ValueError:
        return None


async def list_federated_posts(
    session: AsyncSession,
    *,
    limit: int = 50,
    cursor: Optional[str] = None,
    include_replies: bool = False,
    origin: Optional[str] = None,
) -> List[FederatedObject]:
    """Public posts received from active peers, newest first.

    Excludes deleted objects, anything addressed to an audience other than
    ``public``, and everything from peers that are not ``active`` (pending,
    suspended, blocked or removed). ``cursor`` is :func:`encode_cursor` of the
    last row of the previous page. Returns up to ``limit`` rows.
    """
    types = list(FEED_TYPES) if include_replies else ["post"]
    active = select(FederatedPeer.domain).where(
        FederatedPeer.status == FederatedPeerStatus.ACTIVE,
        FederatedPeer.peering_policy != FederationPeeringPolicy.SUSPENDED,
    )
    stmt = select(FederatedObject).where(
        FederatedObject.is_local == False,  # noqa: E712
        FederatedObject.is_deleted == False,  # noqa: E712
        FederatedObject.activity == "Create",
        FederatedObject.obj_type.in_(types),
        FederatedObject.payload.is_not(None),
        or_(
            FederatedObject.audience.is_(None),
            FederatedObject.audience == _PUBLIC_AUDIENCE,
        ),
        FederatedObject.origin_domain.in_(active),
        FederatedObject.origin_created_at.is_not(None),
    )
    if origin:
        stmt = stmt.where(FederatedObject.origin_domain == origin.strip().lower())
    after = _decode_cursor(cursor)
    if after is not None:
        stamp, ident = after
        stmt = stmt.where(
            or_(
                FederatedObject.origin_created_at < stamp,
                (FederatedObject.origin_created_at == stamp)
                & (FederatedObject.id < ident),
            )
        )
    stmt = stmt.order_by(
        FederatedObject.origin_created_at.desc(), FederatedObject.id.desc()
    ).limit(max(1, min(int(limit), 200)))
    return list((await session.exec(stmt)).all())


def _rewrite_mentions(html: str, origin: str) -> str:
    # render_content_html links @name to this server's /user/name; on a
    # remote post the name belongs to the origin.
    return html.replace('href="/user/', f'href="https://{origin}/user/')


def federated_post_view(obj: FederatedObject) -> Dict[str, Any]:
    """The API view of a cached remote post (see FederatedPostResponse)."""
    from txwtf.core.social import render_content_html

    try:
        payload = json.loads(obj.payload or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    content = payload.get("content")
    content = content if isinstance(content, str) else ""
    origin = obj.origin_domain
    actor = (obj.actor or "").lstrip("@")
    username = actor.rsplit("@", 1)[0] if "@" in actor else actor
    remote_id = payload.get("post_id")
    edited_at = payload.get("edited_at")
    reply_to_id = payload.get("reply_to_id")
    return {
        "object_id": obj.object_id,
        "origin_domain": origin,
        "actor": actor or None,
        "author_username": username or None,
        "content": content,
        "content_html": _rewrite_mentions(render_content_html(content), origin),
        "created_at": _aware(obj.origin_created_at),
        "received_at": _aware(obj.received_at),
        "edited_at": edited_at if isinstance(edited_at, str) else None,
        "is_reply": obj.obj_type == "reply",
        "remote_post_id": remote_id if isinstance(remote_id, int) else None,
        "remote_reply_to_id": (reply_to_id if isinstance(reply_to_id, int) else None),
        "url": (
            f"https://{origin}/app/post/{remote_id}"
            if isinstance(remote_id, int)
            else None
        ),
    }


# ---------------------------------------------------------------------------
# Discovery helpers for admins
# ---------------------------------------------------------------------------


def descriptor_url(peer: FederatedPeer) -> str:
    """URL of a peer's ``/.well-known/txwtf`` descriptor.

    The descriptor lives at the root of the peer's site, not under its
    federation API base (``https://<domain>/federation``), so a trailing
    ``/federation`` is dropped from the base URL. Without a base URL the
    peer's domain is used.
    """
    base = _base(peer)
    if not base:
        return f"https://{peer.domain}/.well-known/txwtf"
    if base.endswith("/federation"):
        base = base[: -len("/federation")]
    return base + "/.well-known/txwtf"


async def discover_peer(session: AsyncSession, domain: str) -> Dict[str, Optional[str]]:
    """Read a peer's federation base URL and signing key from its descriptor.

    Fetches ``https://<domain>/.well-known/txwtf`` and the key it names from
    ``https://<domain>/federation/keys/<fingerprint>`` (checked against the
    fingerprint). Both must belong to ``domain``: a descriptor that names
    another domain or points its API elsewhere is refused. Raises
    :class:`FederationError` when the peer cannot be discovered.
    """
    from urllib.parse import urlparse

    from txwtf.core.codes import ErrorCode

    domain = (domain or "").strip().lower()
    try:
        doc = await fed._fetch_key_document(f"https://{domain}/.well-known/txwtf")
    except Exception as exc:  # noqa: BLE001
        raise FederationError(
            ErrorCode.FederationKeyNotFound,
            f"Could not fetch the descriptor of {domain}: {exc}",
        )
    if not isinstance(doc, dict) or (doc.get("domain") or "").lower() != domain:
        raise FederationError(
            ErrorCode.FederationKeyNotFound,
            f"{domain} did not serve a federation descriptor for itself",
        )
    base = doc.get("federation_api_base")
    parsed = urlparse(base) if isinstance(base, str) else None
    if (
        parsed is None
        or parsed.scheme != "https"
        or (parsed.hostname or "").lower() != domain
    ):
        raise FederationError(
            ErrorCode.FederationKeyNotFound,
            f"{domain}'s descriptor names a federation API on another host",
        )
    key_id = (doc.get("key_id") or "").strip().lower()
    if not key_id or fed.signer_domain_from_key_id(key_id) != domain:
        raise FederationError(
            ErrorCode.FederationKeyNotFound,
            f"{domain}'s descriptor names no signing key of its own",
        )
    public_key = await fed.resolve_origin_key(session, key_id)
    if not public_key:
        raise FederationError(
            ErrorCode.FederationKeyNotFound,
            f"Could not fetch {domain}'s signing key {key_id}",
        )
    return {
        "federation_base_url": base.rstrip("/"),
        "public_key": public_key,
        "public_key_id": key_id,
    }
