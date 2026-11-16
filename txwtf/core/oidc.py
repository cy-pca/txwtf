"""OIDC (OpenID Connect) identity-provider core — Phase 1: signing keys + discovery.

This module lets a tx.wtf deployment act as an **OpenID Connect Provider** for
other applications. It deliberately mirrors :mod:`txwtf.core.federation`'s
key-management pattern: an asymmetric signing key is generated once and
persisted as a flat, namespaced row in ``GlobalSettings`` (``parent_id IS
NULL``), accessed with the same anonymous accessors federation uses so that the
public discovery surface is never blocked by the permissioned settings layer.

Phase 1 scope (this module):

- **Signing key** — an RSA-2048 keypair persisted in settings, used to sign
  ID Tokens (RS256). Idempotent: reused across restarts.
- **JWKS** — the RSA public key published as a JWK / JWK Set for relying
  parties to verify ID Token signatures.
- **Discovery** — the OpenID Provider metadata document
  (``/.well-known/openid-configuration``) and JWKS URI (``/.well-known/jwks.json``).

The discovery document *advertises* the authorization, token, and userinfo
endpoints (``/oauth/authorize``, ``/oauth/token``, ``/oauth/userinfo``), but
those are **implemented in later phases** (see
``docs/roadmap/OIDC_PROVIDER_DESIGN.md``). Phase 1 ships keys + discovery only.
"""

import base64
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

logger = logging.getLogger(__name__)

# Reuse federation's anonymous, permission-bypassing settings accessors and the
# local-domain resolver so the issuer stays consistent with the deployment's
# federation identity.
from txwtf.core.federation import _fed_get, _fed_set, get_local_domain

# Setting var name (flat, namespaced, parent_id IS NULL) — parallels
# ``federation.signing_private_pem``.
_VAR_OIDC_PRIVATE_PEM = "oidc.signing_private_pem"

# ID Token signing algorithm advertised and used for RS256 signatures.
SIGNING_ALG = "RS256"
_RSA_KEY_SIZE = 2048

# OIDC scopes and claims this provider supports at the
# authorization/token/userinfo endpoints. ``offline_access`` grants a rotating
# refresh token (see txwtf.core.oidc_flow) when the client is allowed it.
SCOPES_SUPPORTED = [
    "openid",
    "profile",
    "email",
    "groups",
    "offline_access",
    # Exchangeable for a tx.wtf API session (POST /user/login/oidc). Listed so
    # clients can discover it; only first-party clients are ever granted it.
    "txwtf.api",
]
CLAIMS_SUPPORTED = [
    "sub",
    "iss",
    "aud",
    "exp",
    "iat",
    "email",
    "email_verified",
    "name",
    "given_name",
    "family_name",
    "preferred_username",
    "picture",
    "zoneinfo",
    "txwtf_description",
    "groups",
    # Present only on a brokered identity (docs/FEDERATED_AUTH.md): whether the
    # person authenticated at a peer instance, and which one. Advertised so a
    # relying party can key on provenance without parsing `sub`.
    "federated",
    "home_domain",
]


# ---------------------------------------------------------------------------
# base64url helpers (RFC 7515 — no padding)
# ---------------------------------------------------------------------------


def _b64url(data: bytes) -> str:
    """Base64url-encode ``data`` with padding stripped (JWK/JWS convention)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_to_b64url(value: int) -> str:
    """Encode a non-negative integer as big-endian minimal-length base64url.

    Used for the RSA modulus (``n``) and public exponent (``e``) per RFC 7518.
    """
    length = (value.bit_length() + 7) // 8 or 1
    return _b64url(value.to_bytes(length, "big"))


# ---------------------------------------------------------------------------
# Signing key (RSA-2048, PKCS8 PEM in GlobalSettings)
# ---------------------------------------------------------------------------


async def _load_oidc_private_key(session: AsyncSession) -> RSAPrivateKey | None:
    pem = await _fed_get(session, _VAR_OIDC_PRIVATE_PEM)
    if not pem:
        return None
    return serialization.load_pem_private_key(pem.encode("utf-8"), password=None)


async def get_or_create_oidc_signing_key(
    session: AsyncSession, do_commit: bool = True
) -> RSAPrivateKey:
    """Deprecated: return the ACTIVE signing key's private half.

    Key material moved to the ``oidc_signing_key`` table when rotation landed,
    so that several keys can be published at once. This shim delegates there
    rather than reading the old single-key setting — a caller that signed with
    the settings key after a rotation would produce tokens no published JWK
    verifies. Prefer :func:`get_active_signing_key`, which also yields the
    ``kid`` that belongs to the key.
    """
    record = await get_active_signing_key(session)
    return _load_pem(record.private_pem)


async def ensure_oidc_signing_key(session: AsyncSession) -> None:
    """Create the signing key at startup if it does not exist yet.

    Without this the key is generated lazily by the first request that needs
    it — including the anonymous ``/.well-known/jwks.json``, which lets a burst
    of concurrent first-boot requests each generate and persist their own key
    (and pays a multi-hundred-millisecond RSA keygen on the event loop).
    """
    await get_active_signing_key(session)


# ---------------------------------------------------------------------------
# Key rotation
# ---------------------------------------------------------------------------

# How long a retired key keeps being published in the JWKS after rotation.
# It must comfortably exceed the ID token lifetime (10 minutes) so no live
# token is orphaned, plus the discovery cache window (5 minutes) so a relying
# party that cached the old JWKS still finds the key it needs.
KEY_RETIREMENT_GRACE_SECONDS = 24 * 3600


def _generate_key() -> RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=_RSA_KEY_SIZE)


def _private_pem(private_key: RSAPrivateKey) -> str:
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


def _load_pem(pem: str) -> RSAPrivateKey:
    return serialization.load_pem_private_key(pem.encode("utf-8"), password=None)


def load_signing_key(record) -> RSAPrivateKey:
    """Deserialize an :class:`OIDCSigningKey` row's private key."""
    return _load_pem(record.private_pem)


async def _migrate_legacy_key(session: AsyncSession) -> Optional["OIDCSigningKey"]:
    """Adopt the pre-rotation single key from GlobalSettings, if present.

    Earlier releases stored one key under ``oidc.signing_private_pem``. Moving
    it into the table rather than generating a fresh one keeps every ID token
    already in the wild verifiable, and keeps the deployment's ``kid`` stable.
    The setting is intentionally left in place so a rollback still finds it.
    """
    from txwtf.core.model import OIDCSigningKey

    pem = await _fed_get(session, _VAR_OIDC_PRIVATE_PEM)
    if not pem:
        return None
    private_key = _load_pem(pem)
    kid = kid_for_key(private_key)
    existing = (
        await session.exec(select(OIDCSigningKey).where(OIDCSigningKey.kid == kid))
    ).first()
    if existing is not None:
        return existing
    record = OIDCSigningKey(kid=kid, private_pem=pem, algorithm=SIGNING_ALG)
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return record


async def get_active_signing_key(session: AsyncSession) -> "OIDCSigningKey":
    """Return the key that should sign new tokens, creating one if needed.

    The active key is the newest row with no ``retired_time``. On a deployment
    that predates rotation the legacy settings key is adopted first so its
    ``kid`` — and every token already signed with it — stays valid.
    """
    from txwtf.core.model import OIDCSigningKey

    active = (
        await session.exec(
            select(OIDCSigningKey)
            .where(OIDCSigningKey.retired_time == None)  # noqa: E711
            .order_by(OIDCSigningKey.id.desc())
        )
    ).first()
    if active is not None:
        return active

    migrated = await _migrate_legacy_key(session)
    if migrated is not None:
        return migrated

    private_key = _generate_key()
    record = OIDCSigningKey(
        kid=kid_for_key(private_key),
        private_pem=_private_pem(private_key),
        algorithm=SIGNING_ALG,
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)

    # Re-read: two workers racing a first boot can each insert, and the signing
    # key must agree with whichever one readers converge on.
    return (
        await session.exec(
            select(OIDCSigningKey)
            .where(OIDCSigningKey.retired_time == None)  # noqa: E711
            .order_by(OIDCSigningKey.id.desc())
        )
    ).first() or record


async def get_publishable_keys(session: AsyncSession) -> List["OIDCSigningKey"]:
    """Every key that must appear in the JWKS: the active one plus any retired
    key still inside its grace window."""
    from txwtf.core.model import OIDCSigningKey

    await get_active_signing_key(session)  # ensure one exists
    now = datetime.now(timezone.utc)
    rows = (
        await session.exec(select(OIDCSigningKey).order_by(OIDCSigningKey.id.desc()))
    ).all()
    keys = []
    for row in rows:
        if row.retired_time is None:
            keys.append(row)
            continue
        expires = row.expires_time
        if expires is None:
            continue
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires > now:
            keys.append(row)
    return keys


async def rotate_signing_key(
    session: AsyncSession, grace_seconds: int = KEY_RETIREMENT_GRACE_SECONDS
) -> "OIDCSigningKey":
    """Mint a new signing key and retire the current one.

    The outgoing key is NOT deleted: it keeps being published for
    ``grace_seconds`` so ID tokens it already signed still verify and relying
    parties with a cached JWKS can still find it. New tokens are signed with
    the new key immediately.
    """
    from txwtf.core.model import OIDCSigningKey

    now = datetime.now(timezone.utc)
    current = await get_active_signing_key(session)

    private_key = _generate_key()
    replacement = OIDCSigningKey(
        kid=kid_for_key(private_key),
        private_pem=_private_pem(private_key),
        algorithm=SIGNING_ALG,
    )
    session.add(replacement)

    # Retire EVERY currently-active key, not just the newest one. There should
    # normally be exactly one, but a first-boot race can insert more than one
    # (the settings-backed uniqueness this used to rely on does not bind — see
    # get_active_signing_key). Retiring only the newest would leave a stray
    # active key in the JWKS forever, and each rotation would leave another.
    existing = (
        await session.exec(
            select(OIDCSigningKey).where(
                OIDCSigningKey.retired_time == None,  # noqa: E711
                OIDCSigningKey.id != replacement.id,
            )
        )
    ).all()
    for row in existing:
        if row.kid == replacement.kid:
            continue
        row.retired_time = now
        row.expires_time = now + timedelta(seconds=grace_seconds)
        session.add(row)

    await session.commit()
    await session.refresh(replacement)
    logger.info(
        "OIDC signing key rotated: %s -> %s (old key published until %s)",
        current.kid,
        replacement.kid,
        current.expires_time,
    )
    try:
        from txwtf.core import log_system_change
        from txwtf.core.codes import SystemLogEventCode

        await log_system_change(
            session,
            SystemLogEventCode.OIDCSigningKeyRotated,
            f"OIDC signing key rotated: {current.kid} retired (published until "
            f"{current.expires_time}), {replacement.kid} now active",
        )
    except Exception:
        logger.exception("Failed to record OIDC key rotation in the system log")
    return replacement


async def prune_expired_signing_keys(session: AsyncSession) -> int:
    """Delete retired keys past their grace window. Returns the count."""
    from txwtf.core.model import OIDCSigningKey

    now = datetime.now(timezone.utc)
    rows = (
        await session.exec(
            select(OIDCSigningKey).where(
                OIDCSigningKey.retired_time != None  # noqa: E711
            )
        )
    ).all()
    removed = 0
    for row in rows:
        expires = row.expires_time
        if expires is None:
            continue
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            await session.delete(row)
            removed += 1
    if removed:
        await session.commit()
    return removed


def _spki_der(private_key: RSAPrivateKey) -> bytes:
    """DER-encoded SubjectPublicKeyInfo for the key's public half."""
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def kid_for_key(private_key: RSAPrivateKey) -> str:
    """Stable key id: base64url of SHA-256 over the DER SPKI.

    Deterministic in the public key material, so it survives restarts and is
    identical for any deployment holding the same key. Exported so signing can
    derive the ``kid`` from the very key object it signs with.
    """
    return _b64url(hashlib.sha256(_spki_der(private_key)).digest())


# Backwards-compatible private alias.
_kid_for = kid_for_key


async def oidc_kid(session: AsyncSession) -> str:
    """Return the ``kid`` of the key currently signing new tokens."""
    return (await get_active_signing_key(session)).kid


def _jwk_for(private_key: RSAPrivateKey, kid: str) -> Dict[str, Any]:
    numbers = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": SIGNING_ALG,
        "kid": kid,
        "n": _int_to_b64url(numbers.n),
        "e": _int_to_b64url(numbers.e),
    }


async def oidc_public_jwk(session: AsyncSession) -> Dict[str, Any]:
    """Return the ACTIVE signing key as a JWK (RFC 7517)."""
    record = await get_active_signing_key(session)
    return _jwk_for(_load_pem(record.private_pem), record.kid)


async def oidc_jwks(session: AsyncSession) -> Dict[str, Any]:
    """Return the JWK Set published at the JWKS URI.

    Contains the active key plus every retired key still inside its grace
    window. Publishing only the active key would break verification of every
    ID token signed moments before a rotation, and of any relying party still
    holding a cached copy of the previous document.
    """
    keys = await get_publishable_keys(session)
    return {
        "keys": [_jwk_for(_load_pem(k.private_pem), k.kid) for k in keys],
    }


# ---------------------------------------------------------------------------
# Issuer & discovery document
# ---------------------------------------------------------------------------


async def oidc_issuer(session: AsyncSession) -> str:
    """Return the issuer identifier ``https://<domain>``.

    Reuses federation's local-domain resolution so the OIDC issuer matches the
    deployment's federation identity.
    """
    domain = await get_local_domain(session)
    return f"https://{domain}"


async def openid_configuration(session: AsyncSession) -> Dict[str, Any]:
    """Build the OpenID Provider metadata document (RFC 8414 / OIDC Discovery).

    The ``authorization_endpoint``/``token_endpoint``/``userinfo_endpoint`` are
    advertised but not implemented until later phases; see the module docstring
    and ``docs/roadmap/OIDC_PROVIDER_DESIGN.md``.
    """
    issuer = await oidc_issuer(session)
    doc = {
        "issuer": issuer,
        "jwks_uri": f"{issuer}/.well-known/jwks.json",
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "userinfo_endpoint": f"{issuer}/oauth/userinfo",
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "introspection_endpoint": f"{issuer}/oauth/introspect",
        "end_session_endpoint": f"{issuer}/oauth/logout",
        # RFC 8628. Only clients an operator opted in may use it.
        "device_authorization_endpoint": f"{issuer}/oauth/device_authorization",
        "response_types_supported": ["code"],
        # Advertised so relying parties can discover form_post/fragment
        # rather than assume the "query" default. Kept in step with
        # txwtf.api.oidc.RESPONSE_MODES_SUPPORTED, which is what actually
        # dispatches -- a metadata document promising a mode the endpoint
        # rejects is worse than omitting it.
        "response_modes_supported": ["query", "fragment", "form_post"],
        "grant_types_supported": [
            "authorization_code",
            "refresh_token",
            "urn:ietf:params:oauth:grant-type:device_code",
        ],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": [SIGNING_ALG],
        "scopes_supported": list(SCOPES_SUPPORTED),
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
            # Public clients (SPAs / native apps): client_id only + mandatory
            # PKCE; no secret is issued for them at registration.
            "none",
        ],
        "code_challenge_methods_supported": ["S256"],
        "claims_supported": list(CLAIMS_SUPPORTED),
        # Revocation and introspection require client authentication, by the
        # same methods the token endpoint accepts.
        "revocation_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
            "none",
        ],
        "introspection_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
            "none",
        ],
        # prompt=none is only honourable once consent is persisted.
        "prompt_values_supported": ["none", "login", "consent"],
        # Back-Channel Logout 1.0. Session-scoped logout is NOT supported:
        # logout tokens carry `sub` only, so a logout ends every session that
        # user has with the client rather than one browser session.
        "backchannel_logout_supported": True,
        "backchannel_logout_session_supported": False,
    }

    # Advertised only when dynamic registration is actually enabled. A
    # registration_endpoint that always answers 403 is worse than an absent
    # one: relying parties discover it and try it.
    from txwtf.api.oidc_registration import registration_enabled

    if registration_enabled():
        doc["registration_endpoint"] = f"{issuer}/oauth/register"

    return doc
