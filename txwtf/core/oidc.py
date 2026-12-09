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
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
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

# What a row of ``oidc_signing_key`` signs (its ``purpose``): ID tokens with
# RSA, or call tokens with Ed25519 (docs/roadmap/CALLS_AND_GUESTS.md, C1e;
# txwtf.core.call_tokens). Every key function takes one and touches only keys
# of that purpose, so a calls key never signs an ID token or appears in the
# OIDC JWKS, and the other way round.
PURPOSE_OIDC = "oidc"
PURPOSE_CALLS = "calls"
PURPOSES = (PURPOSE_OIDC, PURPOSE_CALLS)
_ALGORITHMS = {PURPOSE_OIDC: SIGNING_ALG, PURPOSE_CALLS: "EdDSA"}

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


def _generate_key(purpose: str = PURPOSE_OIDC):
    if purpose == PURPOSE_CALLS:
        return ed25519.Ed25519PrivateKey.generate()
    return rsa.generate_private_key(public_exponent=65537, key_size=_RSA_KEY_SIZE)


def _check_purpose(purpose: str) -> None:
    if purpose not in PURPOSES:
        raise ValueError("unknown signing key purpose: {!r}".format(purpose))


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def key_signs_at(record, now: datetime) -> bool:
    """Whether a key may sign at ``now``: past its ``not_before`` and not yet
    at its ``retired_time``."""
    not_before = _aware(record.not_before)
    retired = _aware(record.retired_time)
    if not_before is not None and not_before > now:
        return False
    return retired is None or retired > now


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


async def _signing_key_now(
    session: AsyncSession, purpose: str, now: datetime
) -> Optional["OIDCSigningKey"]:
    """The newest key of ``purpose`` that may sign at ``now``, or None."""
    from txwtf.core.model import OIDCSigningKey

    rows = (
        await session.exec(
            select(OIDCSigningKey)
            .where(OIDCSigningKey.purpose == purpose)
            .where(
                (OIDCSigningKey.retired_time == None)  # noqa: E711
                | (OIDCSigningKey.retired_time > now)
            )
            .order_by(OIDCSigningKey.id.desc())
        )
    ).all()
    for row in rows:
        if key_signs_at(row, now):
            return row
    return None


async def get_active_signing_key(
    session: AsyncSession, purpose: str = PURPOSE_OIDC
) -> "OIDCSigningKey":
    """Return the key that should sign new tokens, creating one if needed.

    The active key is the newest row of ``purpose`` that may sign now: past its
    ``not_before`` (calls keys) and with no ``retired_time``, or one still in
    the future. On a deployment that predates rotation the legacy settings key
    is adopted first so its ``kid`` — and every token already signed with it —
    stays valid.

    A first key is made only when the purpose has no key at all. When every
    calls key is waiting for its ``not_before`` this raises ``LookupError``
    rather than sign with a key no relay has yet.
    """
    from txwtf.core.model import OIDCSigningKey

    _check_purpose(purpose)
    now = datetime.now(timezone.utc)
    active = await _signing_key_now(session, purpose, now)
    if active is not None:
        return active

    if purpose == PURPOSE_OIDC:
        migrated = await _migrate_legacy_key(session)
        if migrated is not None:
            return migrated
    else:
        any_key = (
            await session.exec(
                select(OIDCSigningKey.id).where(OIDCSigningKey.purpose == purpose)
            )
        ).first()
        if any_key is not None:
            raise LookupError("no {} signing key may sign yet".format(purpose))

    private_key = _generate_key(purpose)
    record = OIDCSigningKey(
        kid=kid_for_key(private_key),
        private_pem=_private_pem(private_key),
        algorithm=_ALGORITHMS[purpose],
        purpose=purpose,
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)

    # Re-read: two workers racing a first boot can each insert, and the signing
    # key must agree with whichever one readers converge on.
    return await _signing_key_now(session, purpose, now) or record


async def get_publishable_keys(
    session: AsyncSession, purpose: str = PURPOSE_OIDC
) -> List["OIDCSigningKey"]:
    """Every key of ``purpose`` that must be published: the active one, any
    retired key still inside its grace window, and (calls) a key waiting for
    its ``not_before``, so verifiers have it before it signs anything."""
    from txwtf.core.model import OIDCSigningKey

    _check_purpose(purpose)
    try:
        await get_active_signing_key(session, purpose)  # ensure one exists
    except LookupError:
        pass  # only keys waiting for their not_before: publish those
    now = datetime.now(timezone.utc)
    rows = (
        await session.exec(
            select(OIDCSigningKey)
            .where(OIDCSigningKey.purpose == purpose)
            .order_by(OIDCSigningKey.id.desc())
        )
    ).all()
    keys = []
    for row in rows:
        if row.retired_time is None:
            keys.append(row)
            continue
        expires = _aware(row.expires_time)
        if expires is None:
            continue
        if expires > now:
            keys.append(row)
    return keys


async def rotate_signing_key(
    session: AsyncSession,
    grace_seconds: int = KEY_RETIREMENT_GRACE_SECONDS,
    purpose: str = PURPOSE_OIDC,
    lead_seconds: int = 0,
) -> "OIDCSigningKey":
    """Mint a new signing key and retire the current one.

    The outgoing key is NOT deleted: it keeps being published for
    ``grace_seconds`` so ID tokens it already signed still verify and relying
    parties with a cached JWKS can still find it.

    With ``lead_seconds`` (calls keys), the new key is published now but signs
    from ``now + lead_seconds`` (its ``not_before``), and the outgoing key keeps
    signing until then: its ``retired_time`` is that moment, and its grace
    window runs from there. Without, the new key signs immediately.
    """
    from txwtf.core.model import OIDCSigningKey

    _check_purpose(purpose)
    now = datetime.now(timezone.utc)
    try:
        current = await get_active_signing_key(session, purpose)
    except LookupError:
        current = None  # a rotation is already waiting for its not_before
    takes_over = now + timedelta(seconds=max(0, int(lead_seconds)))

    private_key = _generate_key(purpose)
    replacement = OIDCSigningKey(
        kid=kid_for_key(private_key),
        private_pem=_private_pem(private_key),
        algorithm=_ALGORITHMS[purpose],
        purpose=purpose,
        not_before=takes_over if lead_seconds else None,
    )
    session.add(replacement)

    # Retire EVERY currently-active key, not just the newest one. There should
    # normally be exactly one, but a first-boot race can insert more than one
    # (the settings-backed uniqueness this used to rely on does not bind — see
    # get_active_signing_key). Retiring only the newest would leave a stray
    # active key in the JWKS forever, and each rotation would leave another.
    #
    # A key already due to retire before the new one takes over (an earlier
    # rotation still inside its lead) keeps that earlier moment.
    existing = (
        await session.exec(
            select(OIDCSigningKey).where(
                OIDCSigningKey.purpose == purpose,
                (OIDCSigningKey.retired_time == None)  # noqa: E711
                | (OIDCSigningKey.retired_time > now),
                OIDCSigningKey.id != replacement.id,
            )
        )
    ).all()
    for row in existing:
        if row.kid == replacement.kid:
            continue
        retired = _aware(row.retired_time)
        if retired is None or retired > takes_over:
            retired = takes_over
        row.retired_time = retired
        row.expires_time = retired + timedelta(seconds=grace_seconds)
        session.add(row)

    await session.commit()
    await session.refresh(replacement)
    if current is not None:
        await session.refresh(current)
    label = "OIDC" if purpose == PURPOSE_OIDC else "Calls"
    old_kid = current.kid if current is not None else "(none signing)"
    old_until = current.expires_time if current is not None else None
    logger.info(
        "%s signing key rotated: %s -> %s from %s (old key published until %s)",
        label,
        old_kid,
        replacement.kid,
        takes_over,
        old_until,
    )
    try:
        from txwtf.core import log_system_change
        from txwtf.core.codes import SystemLogEventCode

        await log_system_change(
            session,
            (
                SystemLogEventCode.OIDCSigningKeyRotated
                if purpose == PURPOSE_OIDC
                else SystemLogEventCode.CallSigningKeyRotated
            ),
            f"{label} signing key rotated: {old_kid} retired at {takes_over} "
            f"(published until {old_until}), {replacement.kid} signs from "
            f"{takes_over}",
        )
    except Exception:
        logger.exception("Failed to record a signing key rotation in the system log")
    return replacement


async def prune_expired_signing_keys(
    session: AsyncSession, purpose: Optional[str] = None
) -> int:
    """Delete retired keys past their grace window (of ``purpose``, or of
    every purpose). Returns the count."""
    from txwtf.core.model import OIDCSigningKey

    now = datetime.now(timezone.utc)
    query = select(OIDCSigningKey).where(
        OIDCSigningKey.retired_time != None  # noqa: E711
    )
    if purpose is not None:
        _check_purpose(purpose)
        query = query.where(OIDCSigningKey.purpose == purpose)
    rows = (await session.exec(query)).all()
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
