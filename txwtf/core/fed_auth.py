"""Federated authentication — identity brokering between txwtf instances.

Federation already moves content, value, search and messaging between instances
over a signed web of trust. It did not move *authentication*: a person whose
account lives on instance B could not sign in to a relying party registered on
instance A, and subjects (``sub``) were local row ids that collide across
instances.

This module closes that. Instance A becomes an **identity broker**: an OpenID
Provider to its relying parties (already true, see ``txwtf.core.oidc_flow``) and
an OpenID *client* of its peers. A relying party integrates with exactly one
issuer and never learns the mesh exists.

    RP -> A /oauth/authorize
       A -> B /oauth/authorize        (A is an RP of B; PKCE, nonce, state)
       B -> A /federation/auth/callback
       A -> B /oauth/token, verify ID token against B's JWKS
       A: (iss, sub) -> FederatedIdentity -> shadow User -> local session
    A -> RP  code; ID token sub = "<uuid>@B", home_domain = "B"

Two legs, two different trust mechanisms, deliberately:

* The **login leg** is ordinary OIDC over public HTTPS. Instances need not share
  a federated network for it to work — the broker only has to reach the peer's
  discovery, JWKS and token endpoints.
* The **bootstrap leg** — how A comes to hold client credentials at B without an
  operator hand-registering N clients on N instances — rides the existing
  Ed25519-signed S2S channel and the peer trust graph.

Everything here defaults closed: federated auth is off, provisioning is
``disabled``, and a peer's group claims grant nothing locally until an operator
says otherwise. See docs/roadmap/FEDERATED_AUTH.md.
"""

import hashlib
import json
import logging
import secrets
import uuid as uuidlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    FEDERATION_AUTH_ALLOW_DISCOVERY,
    FEDERATION_AUTH_DEFAULT_GROUPS,
    FEDERATION_AUTH_DISCOVERY_TTL_SECONDS,
    FEDERATION_AUTH_EMAIL_TRUST_FLOOR,
    FEDERATION_AUTH_ENABLED,
    FEDERATION_AUTH_HTTP_TIMEOUT_SECONDS,
    FEDERATION_AUTH_MIN_TRUST,
    FEDERATION_AUTH_MIRROR_MIN_TRUST,
    FEDERATION_AUTH_PROVISIONING,
    FEDERATION_AUTH_REQUEST_TTL_SECONDS,
)
from txwtf.core.errors import FederationError
from txwtf.core.federation import (
    _fed_get,
    _fed_set,
    get_local_domain,
    get_or_create_signing_key,
    build_key_id,
    sign_request,
    body_sha256_hex,
)
from txwtf.core.model import (
    FederatedAuthGroupPolicy,
    FederatedAuthProvider,
    FederatedAuthRequest,
    FederatedIdentity,
    FederatedPeer,
    FederatedPeerStatus,
    Group,
    GroupAssociation,
    OIDCClient,
    User,
)
from txwtf.core import net_guard

logger = logging.getLogger(__name__)


# Setting var names (flat, namespaced, parent_id IS NULL) — same storage the
# rest of federation config uses, so anonymous flows can read them.
_VAR_AUTH_ENABLED = "federation.auth_enabled"
_VAR_AUTH_PROVISIONING = "federation.auth_provisioning"
_VAR_AUTH_MIN_TRUST = "federation.auth_min_trust"
_VAR_AUTH_EMAIL_TRUST_FLOOR = "federation.auth_email_trust_floor"
_VAR_AUTH_DEFAULT_GROUPS = "federation.auth_default_groups"
_VAR_AUTH_ALLOW_DISCOVERY = "federation.auth_allow_discovery"

PROVISIONING_MODES = ("disabled", "linked_only", "auto")

# Path the broker exposes for the upstream to redirect back to.
CALLBACK_PATH = "/federation/auth/callback"
# Path the broker registers for inbound back-channel logout from an upstream.
LOGOUT_PATH = "/federation/auth/logout"
# S2S path a peer calls to obtain client credentials here.
CLIENT_REGISTRATION_PATH = "/federation/auth/client"

# Scopes the broker asks an upstream for. ``groups`` is requested so the group
# policy has something to act on; it grants nothing by itself.
DEFAULT_UPSTREAM_SCOPES = "openid profile email groups"

# Clock skew tolerated when validating an upstream ID token's iat/exp.
ID_TOKEN_SKEW_SECONDS = 120


class FederatedAuthError(FederationError):
    """A delegated authentication could not be completed."""


# ---------------------------------------------------------------------------
# Outbound HTTP
#
# Every broker call goes through here so SSRF containment and the timeout are
# enforced in exactly one place. ``set_transport`` swaps the transport for the
# in-process multi-domain test harness, which speaks ASGI rather than TCP.
# ---------------------------------------------------------------------------

TransportFn = Callable[..., Awaitable[Tuple[int, Dict[str, Any]]]]

_TRANSPORT: Optional[TransportFn] = None


def set_transport(transport: Optional[TransportFn]) -> None:
    """Install (or clear) the outbound transport used for broker calls."""
    global _TRANSPORT
    _TRANSPORT = transport


def reset_state() -> None:
    """Drop the installed transport. Called between tests."""
    set_transport(None)


async def _default_transport(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, str]] = None,
    data: Optional[Dict[str, str]] = None,
    content: Optional[bytes] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    # An issuer URL can be influenced by whoever registered the provider, so it
    # is validated before every fetch rather than only at registration.
    net_guard.assert_safe_url(url)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        resp = await client.request(
            method.upper(),
            url,
            headers=headers,
            params=params,
            data=data,
            content=content,
        )
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = {}
        return resp.status_code, body if isinstance(body, dict) else {"data": body}


async def _http(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, str]] = None,
    data: Optional[Dict[str, str]] = None,
    content: Optional[bytes] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    """Make one outbound broker call.

    ``content`` carries a body verbatim. A signed S2S body MUST travel this way
    rather than as an object the transport re-encodes: the detached signature
    covers a digest of exact bytes, and any re-serialization (key order,
    separators) invalidates it on the receiver.
    """
    transport = _TRANSPORT or _default_transport
    return await transport(
        method,
        url,
        headers=headers,
        params=params,
        data=data,
        content=content,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _truthy(val: Optional[str], default: int) -> bool:
    if val is None:
        return bool(int(default))
    return val.strip().lower() in ("1", "true", "yes", "on")


async def is_auth_enabled(session: AsyncSession) -> bool:
    return _truthy(await _fed_get(session, _VAR_AUTH_ENABLED), FEDERATION_AUTH_ENABLED)


async def set_auth_enabled(
    session: AsyncSession, enabled: bool, do_commit: bool = True
) -> bool:
    await _fed_set(
        session, _VAR_AUTH_ENABLED, "1" if enabled else "0", do_commit=do_commit
    )
    return enabled


async def get_provisioning(session: AsyncSession) -> str:
    val = (await _fed_get(session, _VAR_AUTH_PROVISIONING) or "").strip().lower()
    return val if val in PROVISIONING_MODES else FEDERATION_AUTH_PROVISIONING


async def set_provisioning(
    session: AsyncSession, mode: str, do_commit: bool = True
) -> str:
    mode = (mode or "").strip().lower()
    if mode not in PROVISIONING_MODES:
        raise FederatedAuthError(
            ErrorCode.FederationAuthProvisioningDenied,
            f"Invalid provisioning mode {mode!r}; expected one of {PROVISIONING_MODES}",
        )
    await _fed_set(session, _VAR_AUTH_PROVISIONING, mode, do_commit=do_commit)
    return mode


async def _setting_decimal(session, var: str, default: str) -> Decimal:
    val = await _fed_get(session, var)
    try:
        return Decimal(val) if val is not None else Decimal(default)
    except Exception:  # noqa: BLE001
        return Decimal(default)


async def get_min_trust(session: AsyncSession) -> Decimal:
    return await _setting_decimal(
        session, _VAR_AUTH_MIN_TRUST, FEDERATION_AUTH_MIN_TRUST
    )


async def get_email_trust_floor(session: AsyncSession) -> Decimal:
    return await _setting_decimal(
        session, _VAR_AUTH_EMAIL_TRUST_FLOOR, FEDERATION_AUTH_EMAIL_TRUST_FLOOR
    )


async def get_default_groups(session: AsyncSession) -> List[str]:
    """The local groups a brokered identity joins when no policy names them.

    An explicitly stored list is used as is. Otherwise -- the shipped default
    -- it is the deployment's own default user group, the one every
    self-registered account joins, followed by FEDERATION_AUTH_DEFAULT_GROUPS.
    A person provisioned through a trusted peer is then an ordinary user here,
    which is what lets them use the API and the SPA. Who gets provisioned at
    all is still gated by the provisioning mode and the peer trust floor, and
    what the peer's OWN group claims grant is still the provider's policy
    (``ignore`` by default).

    The default user group is read at call time rather than written into the
    constant, because a deployment may have renamed it.
    """
    val = await _fed_get(session, _VAR_AUTH_DEFAULT_GROUPS)
    if val is not None:
        return [g.strip() for g in val.split(",") if g.strip()]
    from txwtf.core import get_default_user_group

    names = [str(await get_default_user_group(session))]
    names += [g.strip() for g in FEDERATION_AUTH_DEFAULT_GROUPS.split(",")]
    return list(dict.fromkeys(n for n in names if n))


async def allow_discovery(session: AsyncSession) -> bool:
    return _truthy(
        await _fed_get(session, _VAR_AUTH_ALLOW_DISCOVERY),
        FEDERATION_AUTH_ALLOW_DISCOVERY,
    )


async def _http_timeout(session: AsyncSession) -> float:
    return float(FEDERATION_AUTH_HTTP_TIMEOUT_SECONDS)


async def require_auth_enabled(session: AsyncSession) -> None:
    if not await is_auth_enabled(session):
        raise FederatedAuthError(
            ErrorCode.FederationAuthDisabled,
            "Federated authentication is disabled on this domain",
        )


# ---------------------------------------------------------------------------
# Provider registry
# ---------------------------------------------------------------------------


async def get_provider(
    session: AsyncSession, domain: str
) -> Optional[FederatedAuthProvider]:
    domain = (domain or "").strip().lower()
    if not domain:
        return None
    return (
        await session.exec(
            select(FederatedAuthProvider).where(FederatedAuthProvider.domain == domain)
        )
    ).first()


async def list_providers(
    session: AsyncSession, enabled_only: bool = False
) -> List[FederatedAuthProvider]:
    stmt = select(FederatedAuthProvider)
    if enabled_only:
        stmt = stmt.where(FederatedAuthProvider.enabled == True)  # noqa: E712
    rows = (await session.exec(stmt.order_by(FederatedAuthProvider.domain))).all()
    return list(rows)


async def upsert_provider(
    session: AsyncSession,
    domain: str,
    *,
    issuer: str,
    client_id: str,
    client_secret: Optional[str] = None,
    display_name: Optional[str] = None,
    scopes: str = DEFAULT_UPSTREAM_SCOPES,
    enabled: bool = True,
    auto_registered: bool = False,
    group_policy: Optional[FederatedAuthGroupPolicy] = None,
    group_policy_json: Optional[str] = None,
    do_commit: bool = True,
) -> FederatedAuthProvider:
    """Create or update an upstream provider."""
    domain = (domain or "").strip().lower()
    if not domain:
        raise FederatedAuthError(
            ErrorCode.FederationAuthProviderNotFound, "Provider domain is required"
        )
    provider = await get_provider(session, domain)
    if provider is None:
        provider = FederatedAuthProvider(
            domain=domain,
            issuer=issuer,
            client_id=client_id,
            client_secret=client_secret,
            display_name=display_name or domain,
            scopes=scopes,
            enabled=enabled,
            auto_registered=auto_registered,
            group_policy=group_policy or FederatedAuthGroupPolicy.IGNORE,
            group_policy_json=group_policy_json,
        )
        session.add(provider)
    else:
        provider.issuer = issuer
        provider.client_id = client_id
        if client_secret is not None:
            provider.client_secret = client_secret
        if display_name is not None:
            provider.display_name = display_name
        provider.scopes = scopes
        provider.enabled = enabled
        provider.auto_registered = auto_registered
        if group_policy is not None:
            provider.group_policy = group_policy
        if group_policy_json is not None:
            provider.group_policy_json = group_policy_json
        # Credentials changed, so anything cached about the old registration is
        # suspect. Force a re-fetch rather than trusting a stale document.
        provider.discovery_fetched_at = None
        session.add(provider)
    if do_commit:
        await session.commit()
        await session.refresh(provider)
    return provider


async def delete_provider(session: AsyncSession, domain: str) -> bool:
    provider = await get_provider(session, domain)
    if provider is None:
        return False
    await session.delete(provider)
    await session.commit()
    return True


async def set_provider_enabled(
    session: AsyncSession, domain: str, enabled: bool
) -> FederatedAuthProvider:
    provider = await get_provider(session, domain)
    if provider is None:
        raise FederatedAuthError(
            ErrorCode.FederationAuthProviderNotFound, f"No such provider: {domain}"
        )
    provider.enabled = enabled
    session.add(provider)
    await session.commit()
    await session.refresh(provider)
    return provider


# ---------------------------------------------------------------------------
# Trust gate
# ---------------------------------------------------------------------------


async def _peer_for(session: AsyncSession, domain: str) -> Optional[FederatedPeer]:
    return (
        await session.exec(select(FederatedPeer).where(FederatedPeer.domain == domain))
    ).first()


async def peer_trust(session: AsyncSession, domain: str) -> Decimal:
    """Effective trust in ``domain``, or 0 when it is not a peer.

    A manually-configured provider for a non-peer resolves to 0, which is
    correct: trust gates the *automatic* paths (auto-registration, mirroring
    groups, honouring ``email_verified``), and an operator who configures a
    provider by hand has already made the trust decision for the login itself.
    """
    peer = await _peer_for(session, domain)
    if peer is None:
        return Decimal("0")
    if peer.status != FederatedPeerStatus.ACTIVE:
        return Decimal("0")
    return Decimal(peer.effective_trust or 0)


async def assert_peer_may_broker(session: AsyncSession, domain: str) -> FederatedPeer:
    """Require ``domain`` to be an active peer at or above the auth trust floor.

    Used on the S2S bootstrap path, where there is no operator in the loop and
    the peer graph is the only thing vouching for the requester.
    """
    peer = await _peer_for(session, domain)
    if peer is None:
        raise FederatedAuthError(
            ErrorCode.FederationPeerNotFound, f"Unknown peer: {domain}"
        )
    if peer.status == FederatedPeerStatus.BLOCKED:
        raise FederatedAuthError(
            ErrorCode.FederationPeerBlocked, f"Peer is blocked: {domain}"
        )
    if peer.status != FederatedPeerStatus.ACTIVE:
        raise FederatedAuthError(
            ErrorCode.FederationPeerSuspended, f"Peer not active: {domain}"
        )
    floor = await get_min_trust(session)
    if Decimal(peer.effective_trust or 0) < floor:
        raise FederatedAuthError(
            ErrorCode.FederationUntrustedPeer,
            f"Peer {domain} is below the federated-auth trust floor ({floor})",
        )
    return peer


# ---------------------------------------------------------------------------
# Serving side: issuing client credentials to a peer
# ---------------------------------------------------------------------------


def _redirect_uris_for(domain: str) -> List[str]:
    base = f"https://{domain}"
    return [f"{base}{CALLBACK_PATH}"]


def _uri_belongs_to(uri: str, domain: str) -> bool:
    """True when ``uri`` is an https URL on ``domain`` (or a subdomain of it).

    This is the check that stops a peer registering a redirect target it does
    not control and harvesting authorization codes for our users. https only:
    the one hop that carries an authorization code is exactly the hop that must
    not be plaintext, and a federated peer is never loopback.
    """
    from urllib.parse import urlparse

    parsed = urlparse(uri or "")
    host = (parsed.hostname or "").lower()
    domain = (domain or "").lower()
    if not host or not domain:
        return False
    if parsed.scheme != "https" or parsed.fragment:
        return False
    return host == domain or host.endswith("." + domain)


async def issue_peer_client(
    session: AsyncSession,
    peer_domain: str,
    *,
    redirect_uris: Optional[List[str]] = None,
    client_name: Optional[str] = None,
    backchannel_logout_uri: Optional[str] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Mint (or rotate) OIDC client credentials for a peer instance.

    This is the bootstrap that replaces an operator hand-registering N clients
    on N instances: the peer asks over the Ed25519-signed S2S channel, the trust
    graph vouches for it, and it gets back a normal confidential client.

    The returned secret is shown exactly once, as with every other client.
    """
    from txwtf.core.oidc_flow import register_oidc_client, rotate_client_secret
    from txwtf.core.oidc import oidc_issuer

    await require_auth_enabled(session)
    await assert_peer_may_broker(session, peer_domain)

    uris = list(redirect_uris or _redirect_uris_for(peer_domain))
    # Containment: a peer may only ever be sent codes on its own domain.
    bad = [u for u in uris if not _uri_belongs_to(u, peer_domain)]
    if bad:
        raise FederatedAuthError(
            ErrorCode.FederationAuthorityViolation,
            f"Redirect URIs must be https on {peer_domain}: {bad}",
        )
    if backchannel_logout_uri and not _uri_belongs_to(
        backchannel_logout_uri, peer_domain
    ):
        raise FederatedAuthError(
            ErrorCode.FederationAuthorityViolation,
            f"Back-channel logout URI must be https on {peer_domain}",
        )

    # One client per peer, keyed deterministically off the domain so a re-ask
    # rotates the credential in place instead of accumulating registrations.
    client_id = (
        "fedauth-" + hashlib.sha256(peer_domain.encode("utf-8")).hexdigest()[:24]
    )

    existing = (
        await session.exec(select(OIDCClient).where(OIDCClient.client_id == client_id))
    ).first()

    if existing is None:
        client_id, secret = await register_oidc_client(
            session,
            client_name=client_name or f"Federated broker: {peer_domain}",
            redirect_uris=uris,
            scopes=DEFAULT_UPSTREAM_SCOPES,
            is_confidential=True,
            client_id=client_id,
            backchannel_logout_uri=backchannel_logout_uri,
            do_commit=do_commit,
        )
    else:
        existing.redirect_uris = "\n".join(uris)
        existing.backchannel_logout_uri = backchannel_logout_uri
        existing.allowed_scopes = DEFAULT_UPSTREAM_SCOPES
        session.add(existing)
        # Re-asking for credentials means the peer no longer holds a usable
        # secret, so the old one is presumed lost. Rotation is therefore
        # correct -- and it revokes the peer's live grants, signing brokered
        # users out until they authenticate again. ``register_with_peer`` does
        # not re-ask when it already holds a secret, precisely because of that.
        rotated = await rotate_client_secret(session, client_id, do_commit=do_commit)
        if rotated is None:
            raise FederatedAuthError(
                ErrorCode.FederationAuthUpstreamError,
                f"Could not rotate the federated client for {peer_domain}",
            )
        secret = rotated[0]

    return {
        "client_id": client_id,
        "client_secret": secret,
        "issuer": await oidc_issuer(session),
        "redirect_uris": uris,
        "scopes": DEFAULT_UPSTREAM_SCOPES,
    }


# ---------------------------------------------------------------------------
# Client side: registering with a peer, discovery, JWKS
# ---------------------------------------------------------------------------


async def register_with_peer(
    session: AsyncSession,
    peer_domain: str,
    *,
    display_name: Optional[str] = None,
    force: bool = False,
    do_commit: bool = True,
) -> FederatedAuthProvider:
    """Obtain client credentials at ``peer_domain`` and store them as a provider.

    Authenticated with this domain's detached Ed25519 request signature, so the
    peer can tell who is asking without any pre-shared secret.

    A provider that already holds a secret is returned as-is unless ``force``:
    re-asking rotates the credential at the peer, which revokes our live grants
    there and signs every brokered user out.
    """
    await require_auth_enabled(session)
    if not force:
        existing = await get_provider(session, peer_domain)
        if existing is not None and existing.client_secret:
            return existing
    peer = await _peer_for(session, peer_domain)
    if peer is None or not peer.federation_base_url:
        raise FederatedAuthError(
            ErrorCode.FederationPeerNotFound,
            f"No peer with a federation base URL: {peer_domain}",
        )

    local_domain = await get_local_domain(session)
    priv, pub = await get_or_create_signing_key(session)
    key_id = build_key_id(local_domain, pub)

    body = {
        "redirect_uris": _redirect_uris_for(local_domain),
        "client_name": display_name or f"txwtf broker: {local_domain}",
        "backchannel_logout_uri": f"https://{local_domain}{LOGOUT_PATH}",
    }
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = sign_request(
        "POST",
        CLIENT_REGISTRATION_PATH,
        priv,
        key_id,
        body_sha256=body_sha256_hex(raw),
    )
    headers["content-type"] = "application/json"

    base = (peer.federation_base_url or "").rstrip("/")
    # federation_base_url points at ".../federation"; the registration path is
    # rooted, so strip the suffix rather than concatenating it twice.
    if base.endswith("/federation"):
        base = base[: -len("/federation")]
    url = base + CLIENT_REGISTRATION_PATH

    status, payload = await _http(
        "POST",
        url,
        headers=headers,
        content=raw,
        timeout=await _http_timeout(session),
    )
    if status != 200 or not payload.get("client_id"):
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"Peer {peer_domain} refused client registration "
            f"(status {status}): {payload.get('detail') or payload}",
        )

    return await upsert_provider(
        session,
        peer_domain,
        issuer=payload.get("issuer") or f"https://{peer_domain}",
        client_id=payload["client_id"],
        client_secret=payload.get("client_secret"),
        display_name=display_name or peer_domain,
        scopes=payload.get("scopes") or DEFAULT_UPSTREAM_SCOPES,
        auto_registered=True,
        do_commit=do_commit,
    )


def _stale(fetched_at: Optional[datetime], ttl_seconds: int) -> bool:
    if fetched_at is None:
        return True
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - fetched_at).total_seconds() > ttl_seconds


async def provider_discovery(
    session: AsyncSession,
    provider: FederatedAuthProvider,
    *,
    force: bool = False,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Return the upstream's OpenID Provider metadata, cached.

    A briefly unreachable peer must not break an in-flight login, so a cached
    document is preferred over an error whenever one exists.
    """
    if (
        not force
        and provider.discovery_json
        and not _stale(
            provider.discovery_fetched_at, FEDERATION_AUTH_DISCOVERY_TTL_SECONDS
        )
    ):
        return json.loads(provider.discovery_json)

    url = provider.issuer.rstrip("/") + "/.well-known/openid-configuration"
    try:
        status, doc = await _http("GET", url, timeout=await _http_timeout(session))
    except Exception as exc:  # noqa: BLE001
        if provider.discovery_json:
            logger.warning(
                "Discovery fetch for %s failed (%s); serving cached document",
                provider.domain,
                exc,
            )
            return json.loads(provider.discovery_json)
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"Discovery fetch for {provider.domain} failed: {exc}",
        )
    if status != 200 or not doc.get("issuer"):
        if provider.discovery_json:
            return json.loads(provider.discovery_json)
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"Discovery for {provider.domain} returned status {status}",
        )
    # An issuer that does not name itself is either misconfigured or someone
    # else's document; either way we must not build an authorize URL from it.
    if doc["issuer"].rstrip("/") != provider.issuer.rstrip("/"):
        raise FederatedAuthError(
            ErrorCode.FederationAuthIssuerMismatch,
            f"Discovery for {provider.domain} advertises issuer "
            f"{doc['issuer']!r}, expected {provider.issuer!r}",
        )

    provider.discovery_json = json.dumps(doc)
    provider.discovery_fetched_at = datetime.now(timezone.utc)
    session.add(provider)
    if do_commit:
        await session.commit()
    return doc


async def provider_jwks(
    session: AsyncSession,
    provider: FederatedAuthProvider,
    *,
    force: bool = False,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Return the upstream's JWKS, cached, refreshed on a ``kid`` miss."""
    if (
        not force
        and provider.jwks_json
        and not _stale(provider.jwks_fetched_at, FEDERATION_AUTH_DISCOVERY_TTL_SECONDS)
    ):
        return json.loads(provider.jwks_json)

    doc = await provider_discovery(session, provider, do_commit=do_commit)
    url = doc.get("jwks_uri") or (
        provider.issuer.rstrip("/") + "/.well-known/jwks.json"
    )
    status, jwks = await _http("GET", url, timeout=await _http_timeout(session))
    if status != 200 or not jwks.get("keys"):
        if provider.jwks_json:
            return json.loads(provider.jwks_json)
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"JWKS for {provider.domain} returned status {status}",
        )
    provider.jwks_json = json.dumps(jwks)
    provider.jwks_fetched_at = datetime.now(timezone.utc)
    session.add(provider)
    if do_commit:
        await session.commit()
    return jwks


# ---------------------------------------------------------------------------
# The delegated login: begin
# ---------------------------------------------------------------------------


def _s256(verifier: str) -> str:
    import base64

    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def parse_address(address: str) -> Tuple[str, str]:
    """Split ``bob@instance-b`` (or ``@bob@instance-b``) into ``(user, domain)``."""
    raw = (address or "").strip()
    if raw.startswith("@"):
        raw = raw[1:]
    if raw.startswith("acct:"):
        raw = raw[len("acct:") :]
    if "@" not in raw:
        raise FederatedAuthError(
            ErrorCode.FederationAuthProviderNotFound,
            f"Not a federated address: {address!r}",
        )
    local, _, domain = raw.rpartition("@")
    return local, domain.strip().lower()


async def resolve_provider(
    session: AsyncSession, domain: str, *, auto: bool = True
) -> FederatedAuthProvider:
    """Find the provider for ``domain``, optionally bootstrapping one.

    On-demand bootstrap only happens when the operator has allowed discovery
    AND the domain is an active peer above the auth trust floor. Otherwise an
    unknown domain is simply refused.
    """
    provider = await get_provider(session, domain)
    if provider is not None and provider.enabled:
        return provider
    if provider is not None and not provider.enabled:
        raise FederatedAuthError(
            ErrorCode.FederationAuthProviderNotFound,
            f"Provider is disabled: {domain}",
        )
    if not auto or not await allow_discovery(session):
        raise FederatedAuthError(
            ErrorCode.FederationAuthProviderNotFound,
            f"No federated-auth provider configured for {domain}",
        )
    await assert_peer_may_broker(session, domain)
    return await register_with_peer(session, domain)


async def begin_auth(
    session: AsyncSession,
    domain: str,
    *,
    mode: str = "oidc",
    flow_params: Optional[Dict[str, Any]] = None,
    return_to: Optional[str] = None,
    login_hint: Optional[str] = None,
    do_commit: bool = True,
) -> Tuple[str, FederatedAuthRequest]:
    """Start a delegated authentication; return the upstream authorize URL.

    The ``state``/``nonce``/PKCE verifier live in a database row rather than a
    cookie, which is what makes the callback single-use: consumption is an
    update, so a captured callback URL is worthless the second time.
    """
    await require_auth_enabled(session)
    # Expired rows are dead weight and nothing else sweeps them; starting a new
    # login is the natural, bounded moment to clear them.
    await prune_auth_requests(session)
    provider = await resolve_provider(session, domain)
    doc = await provider_discovery(session, provider, do_commit=do_commit)
    authorize_endpoint = doc.get("authorization_endpoint")
    if not authorize_endpoint:
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"{provider.domain} advertises no authorization_endpoint",
        )

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)

    row = FederatedAuthRequest(
        state=state,
        nonce=nonce,
        code_verifier=verifier,
        provider_domain=provider.domain,
        mode=mode,
        flow_params_json=json.dumps(flow_params) if flow_params else None,
        return_to=return_to,
        expires_time=datetime.now(timezone.utc)
        + timedelta(seconds=int(FEDERATION_AUTH_REQUEST_TTL_SECONDS)),
    )
    session.add(row)
    if do_commit:
        await session.commit()
        await session.refresh(row)

    local_domain = await get_local_domain(session)
    query = {
        "response_type": "code",
        "client_id": provider.client_id,
        "redirect_uri": f"https://{local_domain}{CALLBACK_PATH}",
        "scope": provider.scopes or DEFAULT_UPSTREAM_SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": _s256(verifier),
        "code_challenge_method": "S256",
    }
    if login_hint:
        query["login_hint"] = login_hint
    return authorize_endpoint + "?" + urlencode(query), row


async def consume_auth_request(
    session: AsyncSession, state: str
) -> FederatedAuthRequest:
    """Atomically claim the in-flight request for ``state``.

    Anything unknown, already consumed, or expired raises the same error: a
    callback that does not match a live request tells the caller nothing beyond
    "start again".
    """
    row = (
        await session.exec(
            select(FederatedAuthRequest).where(FederatedAuthRequest.state == state)
        )
    ).first()
    invalid = FederatedAuthError(
        ErrorCode.FederationAuthStateInvalid,
        "Authentication request is unknown, expired, or already used",
    )
    if row is None or row.consumed:
        raise invalid
    expires = row.expires_time
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires is not None and expires < datetime.now(timezone.utc):
        raise invalid
    row.consumed = True
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def prune_auth_requests(session: AsyncSession) -> int:
    """Delete expired in-flight rows. Returns the number removed."""
    now = datetime.now(timezone.utc)
    rows = (
        await session.exec(
            select(FederatedAuthRequest).where(FederatedAuthRequest.expires_time < now)
        )
    ).all()
    for row in rows:
        await session.delete(row)
    if rows:
        await session.commit()
    return len(rows)


# ---------------------------------------------------------------------------
# The delegated login: complete
# ---------------------------------------------------------------------------


async def exchange_code(
    session: AsyncSession,
    provider: FederatedAuthProvider,
    code: str,
    code_verifier: str,
) -> Dict[str, Any]:
    """Exchange an authorization code at the upstream token endpoint."""
    doc = await provider_discovery(session, provider)
    token_endpoint = doc.get("token_endpoint")
    if not token_endpoint:
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"{provider.domain} advertises no token_endpoint",
        )
    local_domain = await get_local_domain(session)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": f"https://{local_domain}{CALLBACK_PATH}",
        "client_id": provider.client_id,
        "code_verifier": code_verifier,
    }
    if provider.client_secret:
        data["client_secret"] = provider.client_secret
    status, payload = await _http(
        "POST",
        token_endpoint,
        data=data,
        headers={"content-type": "application/x-www-form-urlencoded"},
        timeout=await _http_timeout(session),
    )
    if status != 200 or not payload.get("id_token"):
        raise FederatedAuthError(
            ErrorCode.FederationAuthUpstreamError,
            f"Token exchange with {provider.domain} failed (status {status}): "
            f"{payload.get('error_description') or payload.get('error') or payload}",
        )
    return payload


def _jwk_to_public_key(jwk: Dict[str, Any]):
    """Build an RSA public key from a JWK (the only key type txwtf issues)."""
    import base64

    from cryptography.hazmat.primitives.asymmetric.rsa import (
        RSAPublicNumbers,
    )

    def _int(val: str) -> int:
        padded = val + "=" * (-len(val) % 4)
        return int.from_bytes(base64.urlsafe_b64decode(padded), "big")

    if jwk.get("kty") != "RSA":
        raise FederatedAuthError(
            ErrorCode.FederationAuthTokenInvalid,
            f"Unsupported upstream key type: {jwk.get('kty')!r}",
        )
    return RSAPublicNumbers(_int(jwk["e"]), _int(jwk["n"])).public_key()


async def verify_upstream_id_token(
    session: AsyncSession,
    provider: FederatedAuthProvider,
    id_token: str,
    nonce: str,
) -> Dict[str, Any]:
    """Verify an upstream ID token and return its claims.

    Checks the signature against the upstream JWKS (refreshing on a ``kid``
    miss, so an upstream key rotation does not lock users out), then ``iss``,
    ``aud``, ``exp``/``iat``, and the ``nonce`` we sent. A failure anywhere is a
    failed login, never a partially-trusted one.
    """
    import jwt
    from jwt import PyJWTError

    try:
        header = jwt.get_unverified_header(id_token)
    except PyJWTError as exc:
        raise FederatedAuthError(
            ErrorCode.FederationAuthTokenInvalid, f"Malformed upstream ID token: {exc}"
        )

    kid = header.get("kid")
    jwks = await provider_jwks(session, provider)
    jwk = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
    if jwk is None:
        # Unknown kid: the upstream most likely rotated. Refetch once.
        jwks = await provider_jwks(session, provider, force=True)
        jwk = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
    if jwk is None:
        raise FederatedAuthError(
            ErrorCode.FederationAuthTokenInvalid,
            f"No upstream key {kid!r} published by {provider.domain}",
        )

    try:
        claims = jwt.decode(
            id_token,
            key=_jwk_to_public_key(jwk),
            algorithms=[header.get("alg") or "RS256"],
            audience=provider.client_id,
            issuer=provider.issuer,
            leeway=ID_TOKEN_SKEW_SECONDS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except PyJWTError as exc:
        raise FederatedAuthError(
            ErrorCode.FederationAuthTokenInvalid,
            f"Upstream ID token from {provider.domain} rejected: {exc}",
        )

    if nonce and claims.get("nonce") != nonce:
        raise FederatedAuthError(
            ErrorCode.FederationAuthTokenInvalid,
            "Upstream ID token nonce does not match the request",
        )
    if not claims.get("sub"):
        raise FederatedAuthError(
            ErrorCode.FederationAuthTokenInvalid, "Upstream ID token carries no subject"
        )
    return claims


# ---------------------------------------------------------------------------
# Identity mapping, shadow accounts, group policy
# ---------------------------------------------------------------------------


def _policy_config(provider: FederatedAuthProvider) -> Dict[str, Any]:
    if not provider.group_policy_json:
        return {}
    try:
        cfg = json.loads(provider.group_policy_json)
        return cfg if isinstance(cfg, dict) else {}
    except (TypeError, ValueError):
        logger.warning("Provider %s has unparseable group policy", provider.domain)
        return {}


async def map_groups(
    session: AsyncSession,
    provider: FederatedAuthProvider,
    remote_groups: List[str],
) -> List[str]:
    """Translate the upstream's group claims into local group names.

    ``ignore`` (the default) grants nothing from the upstream — a peer's ``root``
    must not make anyone an administrator here just because that peer says so.
    ``map`` grants only explicitly listed names. ``mirror`` copies names
    verbatim and is gated on very high trust. A ``deny`` list is applied last in
    every mode, so it cannot be circumvented by the mapping.
    """
    cfg = _policy_config(provider)
    default_groups = cfg.get("default_groups")
    if not isinstance(default_groups, list):
        default_groups = await get_default_groups(session)
    granted: List[str] = [str(g) for g in default_groups if str(g).strip()]

    remote = [str(g).strip() for g in (remote_groups or []) if str(g).strip()]
    policy = provider.group_policy or FederatedAuthGroupPolicy.IGNORE

    if policy == FederatedAuthGroupPolicy.MAP:
        mapping = cfg.get("map")
        if isinstance(mapping, dict):
            for name in remote:
                local = mapping.get(name)
                if local:
                    granted.append(str(local))
    elif policy == FederatedAuthGroupPolicy.MIRROR:
        trust = await peer_trust(session, provider.domain)
        if trust >= Decimal(FEDERATION_AUTH_MIRROR_MIN_TRUST):
            granted.extend(remote)
        else:
            logger.warning(
                "Provider %s requests mirror group policy but resolved trust %s "
                "is below the mirror floor; granting default groups only",
                provider.domain,
                trust,
            )

    deny = cfg.get("deny")
    deny_set = {str(d) for d in deny} if isinstance(deny, list) else set()
    # Deny is applied last, deliberately: a mapping or a mirror must never be
    # able to reintroduce a name the operator excluded.
    out: List[str] = []
    for name in granted:
        if name in deny_set or name in out:
            continue
        out.append(name)
    return out


async def _ensure_group(
    session: AsyncSession, name: str, creator_user_id: int
) -> Optional[Group]:
    """Return the named group, creating it if it does not exist.

    Only groups the policy actually grants are created, so a typo in a mapping
    surfaces as a missing membership rather than a silently-created group with
    no permissions... which is why creation is logged.

    ``creator_user_id`` is a real local user because ``Group.creator_user_id``
    is a foreign key -- its default of ``1`` is a row that need not exist.
    """
    group = (await session.exec(select(Group).where(Group.name == name))).first()
    if group is not None:
        return group
    group = Group(
        name=name,
        desc=f"Federated identity group ({name})",
        creator_user_id=creator_user_id,
    )
    session.add(group)
    await session.flush()
    logger.info("Created group %r for federated identity mapping", name)
    return group


async def _apply_groups(session: AsyncSession, user_id: int, names: List[str]) -> None:
    for name in names:
        group = await _ensure_group(session, name, user_id)
        if group is None or group.id is None:
            continue
        existing = (
            await session.exec(
                select(GroupAssociation).where(
                    GroupAssociation.group_id == group.id,
                    GroupAssociation.user_id == user_id,
                )
            )
        ).first()
        if existing is None:
            session.add(GroupAssociation(group_id=group.id, user_id=user_id))
    await session.flush()


def shadow_username(remote_username: Optional[str], domain: str, subject: str) -> str:
    """Namespaced local username for a brokered identity.

    ``bob@instance-b`` can never collide with a local ``bob``, which is the
    point. Falls back to the subject when the upstream sends no username.
    """
    base = (remote_username or "").strip() or f"user-{subject[:16]}"
    base = base.replace("@", "_").replace(" ", "_")
    return f"{base}@{domain}"[:256]


def _shadow_email(subject: str, domain: str) -> str:
    """A unique, non-deliverable placeholder for the local ``email`` column.

    ``User.email`` is NOT NULL and unique. A brokered identity's real address
    belongs to the home instance and may be absent, unverified, or already
    taken locally by a different person, so the local column gets a stable
    placeholder in the reserved ``.invalid`` TLD (RFC 2606) and the upstream
    address is kept on the FederatedIdentity row.
    """
    digest = hashlib.sha256(f"{subject}@{domain}".encode("utf-8")).hexdigest()[:24]
    return f"fedauth-{digest}@{domain}.invalid"


async def get_identity(
    session: AsyncSession, origin_domain: str, remote_subject: str
) -> Optional[FederatedIdentity]:
    return (
        await session.exec(
            select(FederatedIdentity).where(
                FederatedIdentity.origin_domain == origin_domain,
                FederatedIdentity.remote_subject == remote_subject,
            )
        )
    ).first()


async def link_identity(
    session: AsyncSession,
    origin_domain: str,
    remote_subject: str,
    user_id: int,
    *,
    link_method: str = "linked",
    do_commit: bool = True,
) -> FederatedIdentity:
    """Bind an existing local user to a remote identity.

    Used by an operator (or a user proving both sides) so someone with a local
    account is not handed a second, shadow one.
    """
    existing = await get_identity(session, origin_domain, remote_subject)
    if existing is not None:
        if existing.user_id != user_id:
            raise FederatedAuthError(
                ErrorCode.FederationAuthorityViolation,
                f"{remote_subject}@{origin_domain} is already linked to another user",
            )
        return existing
    identity = FederatedIdentity(
        origin_domain=origin_domain,
        remote_subject=remote_subject,
        user_id=user_id,
        link_method=link_method,
    )
    session.add(identity)
    if do_commit:
        await session.commit()
        await session.refresh(identity)
    return identity


async def resolve_identity(
    session: AsyncSession,
    provider: FederatedAuthProvider,
    claims: Dict[str, Any],
    *,
    do_commit: bool = True,
) -> Tuple[User, FederatedIdentity]:
    """Map verified upstream claims onto a local user, provisioning if allowed.

    The identity is keyed on ``(origin_domain, sub)`` — never on ``sub`` alone.
    Subjects are only unique within their issuer, so keying on the subject would
    merge unrelated people from different instances, which is the exact bug this
    feature exists to fix.
    """
    domain = provider.domain
    subject = str(claims.get("sub"))
    identity = await get_identity(session, domain, subject)

    provisioning = await get_provisioning(session)
    if provisioning == "disabled":
        raise FederatedAuthError(
            ErrorCode.FederationAuthProvisioningDenied,
            "Federated account provisioning is disabled on this domain",
        )

    remote_username = claims.get("preferred_username") or claims.get("name")
    remote_email = claims.get("email")
    remote_groups = claims.get("groups")
    if not isinstance(remote_groups, list):
        remote_groups = []

    # A peer's word on whether an address is verified is only as good as our
    # trust in the peer. Below the floor the address is recorded but never
    # treated as proven -- account recovery must not hinge on a peer's say-so.
    email_verified = bool(claims.get("email_verified"))
    if email_verified:
        trust = await peer_trust(session, domain)
        if trust < await get_email_trust_floor(session):
            email_verified = False

    if identity is None:
        if provisioning != "auto":
            raise FederatedAuthError(
                ErrorCode.FederationAuthProvisioningDenied,
                f"No linked account for {subject}@{domain} and automatic "
                "provisioning is not enabled",
            )
        user = User(
            username=shadow_username(remote_username, domain, subject),
            email=_shadow_email(subject, domain),
            # Not a hash of anything: no password will ever verify against it,
            # and execute_login refuses shadow accounts outright anyway.
            password="!federated",
            name=str(claims.get("name") or remote_username or subject),
            home_domain=domain,
            subject_uuid=str(uuidlib.uuid4()),
            email_verified=False,
            enabled=True,
        )
        session.add(user)
        await session.flush()
        identity = FederatedIdentity(
            origin_domain=domain,
            remote_subject=subject,
            user_id=user.id,
            link_method="auto",
        )
        session.add(identity)
        await session.flush()
        logger.info(
            "Provisioned shadow account %s for %s@%s", user.username, subject, domain
        )
    else:
        if not identity.enabled:
            raise FederatedAuthError(
                ErrorCode.FederationAuthIdentityDisabled,
                f"Federated identity {subject}@{domain} is disabled here",
            )
        user = await session.get(User, identity.user_id)
        if user is None:
            raise FederatedAuthError(
                ErrorCode.FederationAuthProvisioningDenied,
                f"Federated identity {subject}@{domain} points at a missing user",
            )
        if not user.enabled:
            raise FederatedAuthError(
                ErrorCode.DisabledUser, f"Account {user.username} is disabled"
            )

    now = datetime.now(timezone.utc)
    identity.remote_username = (
        str(remote_username)[:256] if remote_username else identity.remote_username
    )
    identity.remote_email = str(remote_email)[:256] if remote_email else None
    identity.remote_email_verified = email_verified
    identity.remote_groups_json = json.dumps(remote_groups)
    identity.last_login_at = now
    session.add(identity)

    # Refresh display attributes on the shadow account only. A *linked* local
    # account belongs to its owner here; a peer must not be able to rewrite it.
    if user.home_domain == domain:
        # The verified address is the home instance's and lives on the identity
        # row. The local column holds a non-deliverable placeholder, so it must
        # never claim to be verified no matter what the upstream asserted.
        user.email_verified = False
        display = claims.get("name") or remote_username
        if display:
            user.name = str(display)[:1024]
        groups = await map_groups(session, provider, remote_groups)
        await _apply_groups(session, user.id, groups)
        session.add(user)

    provider.last_login_at = now
    session.add(provider)

    if do_commit:
        await session.commit()
        await session.refresh(user)
        await session.refresh(identity)
    return user, identity


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------


async def terminate_identity_sessions(
    session: AsyncSession, origin_domain: str, remote_subject: str
) -> int:
    """End every local session and OIDC grant held by a brokered identity.

    Called when the home instance reports a logout, and when a peer is
    suspended or blocked: trust withdrawn upstream has to mean access withdrawn
    here, not merely "no new logins".
    """
    identity = await get_identity(session, origin_domain, remote_subject)
    if identity is None:
        return 0
    return await terminate_user_sessions(session, identity.user_id)


async def terminate_user_sessions(session: AsyncSession, user_id: int) -> int:
    """Deactivate a user's authorized sessions and revoke their OIDC tokens."""
    from txwtf.core.events import emit_sessions_revoked
    from txwtf.core.model import AuthorizedSession, OIDCRefreshToken, OIDCToken

    revoked = []
    rows = (
        await session.exec(
            select(AuthorizedSession).where(
                AuthorizedSession.user_id == user_id,
                AuthorizedSession.active == True,  # noqa: E712
            )
        )
    ).all()
    for row in rows:
        row.active = False
        session.add(row)
        revoked.append(row.uuid)

    for model in (OIDCToken, OIDCRefreshToken):
        tokens = (
            await session.exec(
                select(model).where(
                    model.user_id == user_id,
                    model.revoked == False,  # noqa: E712
                )
            )
        ).all()
        for token in tokens:
            token.revoked = True
            session.add(token)
    await session.commit()
    # Open WebSockets on these sessions, on any worker, close promptly.
    await emit_sessions_revoked(revoked)
    return len(revoked)


async def suspend_provider_identities(session: AsyncSession, domain: str) -> int:
    """Kill live sessions for every identity brokered by ``domain``."""
    identities = (
        await session.exec(
            select(FederatedIdentity).where(FederatedIdentity.origin_domain == domain)
        )
    ).all()
    total = 0
    for identity in identities:
        total += await terminate_user_sessions(session, identity.user_id)
    return total
