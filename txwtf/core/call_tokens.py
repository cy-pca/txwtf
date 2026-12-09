"""Call tokens and the calls signing key (C1e of docs/roadmap/CALLS_AND_GUESTS.md).

A call token admits one member of one call to a call room on the arisrv relay
beside this instance. It is the JWT transfix/libcvc ARIADNE_CALLS.md §2.1
defines: signed with Ed25519 (``alg: EdDSA``, RFC 8037), header
``{"alg":"EdDSA","kid":…,"typ":"cvc-call+jwt"}``, and these claims, in this
order:

====== =================================================================
iss    this instance's base URL (the OIDC issuer, ``https://<domain>``)
aud    the relay's URL (``calls.relay_url``)
call   the call's id: 1 to 64 of ``[A-Za-z0-9_-]``
sub    the member: a user id, or ``guest:<guest id>``
name   the name to show, at most 64 bytes of UTF-8
guest  whether the member is a guest
dk     the member's device key for the relay, base64url of 32 bytes
max    the call's member cap, 2 to 8
media  ``audio`` or ``video``: the most the member may send
iat    now (Unix seconds)
exp    ``iat`` + :data:`TOKEN_LIFETIME_SECONDS`
jti    16 random bytes, base64url
====== =================================================================

Ed25519 is deterministic, so the same key and claims always give the same token
byte for byte; libcvc's CR1 tests verify the vector in tests/test_call_tokens.py.

The keys are ``oidc_signing_key`` rows with ``purpose`` ``calls``
(:mod:`txwtf.core.oidc`). ``txwtf rotate-call-key`` makes a new one that is
published at once (``GET /calls/keys``, ``txwtf call-keys``) but signs only from
its ``not_before``, :data:`ROTATION_LEAD_SECONDS` later, so a relay's key file,
refreshed every 10 minutes, has it first. A retired key stays published for
:data:`txwtf.core.oidc.KEY_RETIREMENT_GRACE_SECONDS`.

Tokens aren't stored: a member who reconnects asks for a new one. TX.WTF
doesn't check that the client holds ``dk``'s private key; the relay does,
through the client's device proof.
"""

import base64
import json
import os
import re
import secrets
import tempfile
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import oidc
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import TXWTFError

#: The JWT ``typ`` of a call token.
TOKEN_TYPE = "cvc-call+jwt"
TOKEN_ALGORITHM = "EdDSA"
#: ``exp - iat``. libcvc refuses more than 300.
TOKEN_LIFETIME_SECONDS = 120
MAX_TOKEN_LIFETIME_SECONDS = 300
#: How long a rotated calls key is published before it signs.
ROTATION_LEAD_SECONDS = 3600
#: libcvc's limit on a call's members.
MAX_CALL_MEMBERS = 8
MEDIA = ("audio", "video")

_CALL_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_NAME_BYTES = 64


class CallTokenError(TXWTFError):
    """A call token that can't be made: bad claims, or no key may sign."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not re.match(r"^[A-Za-z0-9_-]*$", text):
        raise ValueError("not unpadded base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _clip_name(name: str) -> str:
    """At most 64 bytes of UTF-8, cut on a character boundary."""
    raw = (name or "").encode("utf-8")
    if len(raw) <= _MAX_NAME_BYTES:
        return name or ""
    return raw[:_MAX_NAME_BYTES].decode("utf-8", errors="ignore")


def call_claims(
    *,
    issuer: str,
    audience: str,
    call_id: str,
    subject: str,
    name: str,
    guest: bool,
    device_key: str,
    max_members: int,
    media: str,
    issued_at: int,
    lifetime: int = TOKEN_LIFETIME_SECONDS,
    jti: Optional[str] = None,
) -> "OrderedDict[str, Any]":
    """The claims of a call token, checked, in the order the token carries
    them (PyJWT keeps a payload's order; the header's keys are sorted)."""
    bad = CallTokenError(ErrorCode.InvalidInput, "Invalid call token claims")
    if not _CALL_ID.match(call_id or ""):
        raise bad
    try:
        if len(_b64url_decode(device_key)) != 32:
            raise bad
    except (ValueError, TypeError):
        raise bad
    if media not in MEDIA:
        raise bad
    if not 2 <= int(max_members) <= MAX_CALL_MEMBERS:
        raise bad
    if not 0 < int(lifetime) <= MAX_TOKEN_LIFETIME_SECONDS:
        raise bad
    if not issuer or not audience or not subject:
        raise bad
    return OrderedDict(
        (
            ("iss", issuer),
            ("aud", audience),
            ("call", call_id),
            ("sub", str(subject)),
            ("name", _clip_name(name)),
            ("guest", bool(guest)),
            ("dk", device_key),
            ("max", int(max_members)),
            ("media", media),
            ("iat", int(issued_at)),
            ("exp", int(issued_at) + int(lifetime)),
            ("jti", jti if jti is not None else _b64url(secrets.token_bytes(16))),
        )
    )


def sign_call_token(
    private_key: Ed25519PrivateKey, kid: str, claims: Dict[str, Any]
) -> str:
    """Sign ``claims`` as a call token under ``kid``."""
    return jwt.encode(
        dict(claims),
        private_key,
        algorithm=TOKEN_ALGORITHM,
        headers={"kid": kid, "typ": TOKEN_TYPE},
    )


async def mint_call_token(
    session: AsyncSession,
    *,
    call_id: str,
    subject: str,
    name: str,
    guest: bool,
    device_key: str,
    media: str,
    audience: str,
    max_members: int,
    now: Optional[datetime] = None,
    lifetime: int = TOKEN_LIFETIME_SECONDS,
) -> Dict[str, Any]:
    """Mint a call token with the calls key that may sign now.

    Returns ``{token, expires, kid}`` (``expires`` in Unix seconds). The
    caller supplies the relay's URL and the member cap from the call
    settings; the issuer is this instance's base URL.
    """
    now = now or datetime.now(timezone.utc)
    try:
        record = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
    except LookupError:
        raise CallTokenError(
            ErrorCode.CallKeyUnavailable, "No calls signing key may sign yet"
        )
    claims = call_claims(
        issuer=await oidc.oidc_issuer(session),
        audience=audience,
        call_id=call_id,
        subject=subject,
        name=name,
        guest=guest,
        device_key=device_key,
        max_members=max_members,
        media=media,
        issued_at=int(now.timestamp()),
        lifetime=lifetime,
    )
    token = sign_call_token(oidc.load_signing_key(record), record.kid, claims)
    return {"token": token, "expires": claims["exp"], "kid": record.kid}


async def prepare_minter(
    session: AsyncSession,
    *,
    audience: str,
    max_members: int,
    lifetime: int = TOKEN_LIFETIME_SECONDS,
):
    """Read what signing needs (the key that may sign now, the issuer) and
    return ``mint(call_id=, subject=, name=, guest=, device_key=, media=)``,
    which signs in memory and touches no database. For signing under a lock,
    where a read that commits would release it. Raises
    ``CallKeyUnavailable`` at once when no calls key may sign."""
    try:
        record = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
    except LookupError:
        raise CallTokenError(
            ErrorCode.CallKeyUnavailable, "No calls signing key may sign yet"
        )
    key, kid = oidc.load_signing_key(record), record.kid
    issuer = await oidc.oidc_issuer(session)

    def mint(*, call_id, subject, name, guest, device_key, media) -> Dict[str, Any]:
        claims = call_claims(
            issuer=issuer,
            audience=audience,
            call_id=call_id,
            subject=subject,
            name=name,
            guest=guest,
            device_key=device_key,
            max_members=max_members,
            media=media,
            issued_at=int(datetime.now(timezone.utc).timestamp()),
            lifetime=lifetime,
        )
        return {
            "token": sign_call_token(key, kid, claims),
            "expires": claims["exp"],
            "kid": kid,
        }

    return mint


def call_jwk(private_key: Ed25519PrivateKey, kid: str) -> Dict[str, Any]:
    """A calls key's public half as an OKP JWK (RFC 8037)."""
    raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": _b64url(raw),
        "kid": kid,
        "use": "sig",
        "alg": TOKEN_ALGORITHM,
    }


async def call_keys_jwks(session: AsyncSession) -> Dict[str, Any]:
    """The calls keys to publish, as a JWK Set: the one signing, a rotated one
    waiting for its ``not_before``, and retired ones in their grace window.
    What ``GET /calls/keys`` serves and ``txwtf call-keys`` prints."""
    keys = await oidc.get_publishable_keys(session, oidc.PURPOSE_CALLS)
    return {"keys": [call_jwk(oidc.load_signing_key(k), k.kid) for k in keys]}


async def ensure_call_signing_key(session: AsyncSession) -> None:
    """Make the first calls key at startup, so concurrent first requests to
    ``/calls/keys`` don't each make one."""
    try:
        await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
    except LookupError:
        pass  # a rotated key is waiting for its not_before; nothing to make


def write_jwks_file(jwks: Dict[str, Any], path: str) -> None:
    """Write a key set for a relay's ``--call-keys``, replacing the file in
    one step so the relay never reads half of it."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".call-keys.", dir=directory)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(jwks, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def published_kids(jwks: Dict[str, Any]) -> List[str]:
    return [k.get("kid") for k in jwks.get("keys", [])]
