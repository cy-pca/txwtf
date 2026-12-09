"""Calls (docs/roadmap/CALLS_AND_GUESTS.md), prefix ``/calls``.

C1e serves the call-signing public keys: ``GET /calls/keys``, a JWK Set of
Ed25519 (OKP) keys, with no login. A relay's ``--call-keys`` file is the same
set (``txwtf call-keys``), and clients fetch it to check one another's call
tokens (libcvc ARIADNE_CALLS.md §4.2). Ringing, accepting and the token route
come in C1c.
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import call_tokens
from txwtf.core.db import SYSTEM_USER_ID, get_session

# A relay refreshes its key file every 10 minutes and a rotated key is
# published an hour before it signs, so a minute of caching costs nothing.
_KEYS_CACHE_CONTROL = "public, max-age=60"


def get_calls_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(tags=["calls"])

    @router.get("/keys", summary="Call-signing public keys (JWK Set)")
    async def call_keys():
        """The Ed25519 keys call tokens are signed with, as a JWK Set
        (``kty: OKP``, ``crv: Ed25519``): the key signing now, one waiting for
        its ``not_before``, and retired ones still in their grace window."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            keys = await call_tokens.call_keys_jwks(session)
        return JSONResponse(
            content=keys,
            media_type="application/jwk-set+json",
            headers={"Cache-Control": _KEYS_CACHE_CONTROL},
        )

    return router
