"""Guest sign-in and the routes a guest session may use.

C1a of docs/roadmap/CALLS_AND_GUESTS.md. The routes (prefix ``/guest``):

- ``POST /guest/challenge``: ``{challenge, expires_in}``, single use.
- ``POST /guest/login {device_key, challenge, signature}``: a session, as
  ``POST /user/login`` returns, for the guest the device key is.
- ``POST /guest/login/hub {client_id}``: the guest for a sublevels hub's NMDC
  client; only a caller holding ``GuestLoginAsHub``.
- ``POST /guest/merge {guest_token, challenge, signature}``: under an
  account's session, move the guest whose session ``guest_token`` is into the
  account. The guest's device signs a fresh challenge, as at sign-in.

A guest session is refused on every route not in :data:`GUEST_ROUTES` with 403
``GuestNotAllowed`` (``JWTBearer``), and is anonymous to a route that takes an
optional login (``JWTBearerOptional``). The list is what a guest is for: its own
record and presence, the DMs it is in, starting a 1:1 DM, blocking, and its
event socket.
"""

import logging
import re
from datetime import timedelta
from typing import Any, Dict, Optional, Pattern, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import Annotated

from txwtf.core import authorize_database_session, guests, request_compat
from txwtf.core import ratelimit as rl
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import GuestError
from txwtf.core.model import User

logger = logging.getLogger(__name__)


def _route(methods: str, pattern: str) -> Tuple[Tuple[str, ...], Pattern]:
    return tuple(methods.split()), re.compile(pattern)


#: (methods, path) a guest session may use. Anything else answers 403
#: GuestNotAllowed. tests/test_guests.py asserts each one matches a live route.
GUEST_ROUTES = (
    # Its own record, sessions and presence.
    _route("GET", r"^/user/$"),
    _route("GET", r"^/user/sessions$"),
    _route("POST", r"^/user/logout$"),
    _route("GET", r"^/user/by-username/[^/]+$"),
    _route("GET PUT", r"^/user/status$"),
    _route("GET", r"^/user/[^/]+/status$"),
    _route("POST", r"^/user/heartbeat$"),
    # Its event socket.
    _route("POST", r"^/ws/ticket$"),
    # The DMs it is in, and starting a 1:1 one.
    _route("GET POST", r"^/social/dm/conversations$"),
    _route("GET POST", r"^/social/dm/conversations/[^/]+/messages$"),
    _route("GET", r"^/social/dm/conversations/[^/]+/participants$"),
    _route("POST", r"^/social/dm/conversations/[^/]+/read$"),
    _route("POST", r"^/social/dm/conversations/[^/]+/leave$"),
    _route("GET POST", r"^/social/dm/messages/[^/]+/reactions$"),
    _route("DELETE", r"^/social/dm/messages/[^/]+/reactions/[^/]+$"),
    # Blocking, and its own call and DM rules.
    _route("POST DELETE", r"^/social/block/[^/]+$"),
    _route("GET", r"^/social/block/check/[^/]+$"),
    _route("GET", r"^/social/blocks$"),
    _route("GET PUT", r"^/calls/policy$"),
    # Calls (CALLS_AND_GUESTS.md, C1c).
    _route("GET POST", r"^/calls$"),
    _route("GET", r"^/calls/[^/]+$"),
    _route("POST", r"^/calls/[^/]+/(accept|decline|leave|token)$"),
)


def guest_route_allowed(method: str, path: str) -> bool:
    for methods, pattern in GUEST_ROUTES:
        if method in methods and pattern.match(path):
            return True
    return False


def guest_refused() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail="Guests can't use this; sign in to an account ({})".format(
            ErrorCode.GuestNotAllowed.name
        ),
    )


_ERROR_STATUS = {
    ErrorCode.GuestLoginRefused: 401,
    ErrorCode.GuestsDisabled: 403,
    ErrorCode.GuestNotAllowed: 403,
    ErrorCode.DisabledUser: 401,
}


class GuestChallengeResponse(BaseModel):
    challenge: str = Field(description="32 random bytes, base64url; single use")
    expires_in: int = Field(description="Seconds until the challenge expires")


class GuestLoginReq(BaseModel):
    device_key: str = Field(
        max_length=64, description="The Ed25519 device public key, base64url"
    )
    challenge: str = Field(max_length=64)
    signature: str = Field(
        max_length=128,
        description=(
            'Ed25519 over "txwtf-guest-v1\\0", this instance\'s base URL, a '
            "NUL, and the challenge text; base64url"
        ),
    )
    expire_delta: Optional[timedelta] = Field(
        default=None, description="Session lifetime; at most 24 hours (the default)"
    )


class GuestHubLoginReq(BaseModel):
    client_id: str = Field(max_length=128, description="The hub's relay client id")
    expire_delta: Optional[timedelta] = None


class GuestMergeReq(BaseModel):
    guest_token: str = Field(max_length=4096)
    challenge: str = Field(max_length=64, description="From POST /guest/challenge")
    signature: str = Field(
        max_length=128,
        description="The guest's device key over the challenge, as at /guest/login",
    )


async def guest_merge_offer(
    engine: AsyncEngine,
    guest_token: Optional[str],
    jwt_secret: str,
    jwt_algorithm: str,
    account_user_id: int,
) -> Optional[Dict[str, Any]]:
    """The login response's ``guest_merge``, or None.

    Only when ``guests.offer_merge_on_signin`` is on and ``guest_token`` is a
    live guest session. Any failure is no offer: it never fails the login.
    """
    if not guest_token:
        return None
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if not await guests.offer_merge_on_signin(session):
                return None
            account = await session.get(User, account_user_id)
            if account is None or account.is_guest:
                return None
            guest = await guests.guest_from_token(
                session, guest_token, jwt_secret, jwt_algorithm
            )
            # A hub's guest has no device key to prove a merge with.
            if guest is None or (guest.guest_key or "").startswith(
                guests.HUB_KEY_PREFIX
            ):
                return None
            return await guests.merge_summary(session, guest, account_user_id)
    except Exception:
        logger.exception("Could not build a guest merge offer")
        return None


def get_guest_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors
    from txwtf.api.model import LoginResponse
    from txwtf.api import _scrub_password

    router = APIRouter(
        tags=["guest"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Refused"},
            403: {"description": "Guests are off, or not allowed here"},
            429: {"description": "Too many requests"},
        },
    )

    def _login_response(user: User, payload: Dict[str, Any]) -> LoginResponse:
        from datetime import datetime

        return LoginResponse(
            user=_scrub_password(user),
            expires=datetime.fromtimestamp(payload["expires"]),
            token=payload["token"],
            session_uuid=payload["uuid"],
            force_password_change=False,
        )

    def _charge_guest_create(request: Request):
        async def charge():
            identity = rl.client_identity(
                request.client.host if request.client else None,
                request.headers.get("x-forwarded-for"),
            )
            decision = await rl.check_rate_limit(
                "ip:" + rl.client_bucket(identity), rl.get_policy("guest_create")
            )
            if not decision.allowed:
                raise HTTPException(
                    status_code=429,
                    detail="Too many new guests from this address",
                    headers=decision.headers,
                )

        return charge

    @router.post(
        "/challenge",
        response_model=GuestChallengeResponse,
        summary="Get a guest sign-in challenge",
    )
    async def challenge() -> GuestChallengeResponse:
        """A single-use challenge for POST /guest/login, good for 60 seconds."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if not await guests.guests_enabled(session):
                    raise GuestError(
                        ErrorCode.GuestsDisabled, "Guest sign-in is off here"
                    )
        store = guests.get_challenge_store()
        try:
            value = await store.issue()
        except guests.GuestChallengeStoreFull:
            raise HTTPException(status_code=503, detail="Try again shortly")
        return GuestChallengeResponse(challenge=value, expires_in=store.ttl_seconds)

    @router.post(
        "/login",
        response_model=LoginResponse,
        summary="Sign in as a guest with a device key",
    )
    async def login(body: GuestLoginReq, request: Request) -> LoginResponse:
        """Sign the challenge with the device key; the same key is always the
        same guest here. 401 GuestLoginRefused for a bad, reused or expired
        challenge or signature, whichever it was."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user, payload = await guests.device_key_login(
                    session,
                    body.device_key,
                    body.challenge,
                    body.signature,
                    jwt_secret,
                    jwt_algorithm,
                    request_compat(request, request.headers.get("user-agent")),
                    body.expire_delta,
                    before_create=_charge_guest_create(request),
                )
        return _login_response(user, payload)

    # The hub route doesn't charge guest_create: its caller is a hub's own
    # service account (GuestLoginAsHub), which signs every NMDC client of the
    # hub in from one address.
    @router.post(
        "/login/hub",
        response_model=LoginResponse,
        summary="Sign a hub's client in as a guest",
    )
    async def login_hub(
        body: GuestHubLoginReq,
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> LoginResponse:
        """For a sublevels hub's service account (``GuestLoginAsHub``): the
        guest keyed by ``hub:<client_id>``, made on first use."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=token_payload["user_id"]) as caller:
                await authorize_database_session(caller, PermissionCode.GuestLoginAsHub)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user, payload = await guests.hub_login(
                    session,
                    body.client_id,
                    jwt_secret,
                    jwt_algorithm,
                    request_compat(request, request.headers.get("user-agent")),
                    body.expire_delta,
                )
        return _login_response(user, payload)

    @router.post("/merge", summary="Merge a guest into the signed-in account")
    async def merge(
        body: GuestMergeReq,
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> Dict[str, Any]:
        """Under the account's session, with the guest's live session token
        and its device's signature over a fresh challenge (as at
        /guest/login): the guest's 1:1 and group conversations and its blocks
        move to the account, and the guest is removed, all or nothing. Both
        sessions must be live; a hub's guest can't be merged."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if not await guests.offer_merge_on_signin(session):
                    raise GuestError(
                        ErrorCode.GuestsDisabled, "Merging guests is off here"
                    )
                guest = await guests.guest_from_token(
                    session, body.guest_token, jwt_secret, jwt_algorithm
                )
                if guest is None:
                    raise GuestError(
                        ErrorCode.GuestLoginRefused,
                        "guest_token is not a live guest session",
                    )
                await guests.verify_merge_proof(
                    session, guest, body.challenge, body.signature
                )
                account = await session.get(User, token_payload["user_id"])
                guest_name = guest.username
                moved = await guests.merge_guest(
                    session,
                    guest,
                    account,
                    request_compat(request, request.headers.get("user-agent")),
                )
        return {"merged": guest_name, **moved}

    return router
