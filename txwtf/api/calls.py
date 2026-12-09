"""Calls (docs/roadmap/CALLS_AND_GUESTS.md), prefix ``/calls``.

=================================  ===========================================
``POST /calls``                    Start a call in a conversation and ring its
                                   other members; a live call there is
                                   returned as it is. 403 ``CallUnavailable``
                                   when refused as a whole, for any reason.
``GET /calls?live=1``              The caller's live calls (without ``live``,
                                   its recent ones).
``GET /calls/{id}``                A call the caller is a member of.
``POST /calls/{id}/accept``        Accept on this device: ``{token, relay_url,
                                   expires}``. 409 ``CallFull`` past
                                   ``calls.max_members``.
``POST /calls/{id}/decline``       Decline on every device.
``POST /calls/{id}/leave``         Leave; the call ends below two members.
``POST /calls/{id}/token``         A new token for a member still in the call.
``GET /calls/keys``                The call-signing public keys (C1e).
``GET /calls/config``              ``{enabled, allow_anonymous, relay_url,
                                   max_members}``.
=================================  ===========================================

``/keys`` and ``/config`` need no login. The keys are a JWK Set of Ed25519
(OKP) keys; a relay's ``--call-keys`` file is the same set (``txwtf
call-keys``), and clients fetch it to check one another's call tokens (libcvc
ARIADNE_CALLS.md §4.2).
"""

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import Annotated

from txwtf.core import call_tokens, calls
from txwtf.core.codes import ErrorCode
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import User

_ERROR_STATUS = {
    ErrorCode.CallUnavailable: 403,
    ErrorCode.CallNotFound: 404,
    ErrorCode.CallFull: 409,
    ErrorCode.CallEnded: 409,
    ErrorCode.CallBusy: 409,
    ErrorCode.CallKeyUnavailable: 503,
}


class StartCallReq(BaseModel):
    conversation_id: int
    video: bool = False


def _device_key(value: str) -> str:
    """43 base64url characters, unpadded, decoding to 32 bytes (the ``dk`` a
    call token carries)."""
    import base64
    import re

    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise ValueError("device_key must be 43 base64url characters")
    if len(base64.urlsafe_b64decode(value + "=")) != 32:
        raise ValueError("device_key must be 32 bytes")
    return value


class AcceptReq(BaseModel):
    device_key: str = Field(
        description="This device's key for the relay (libcvc relay-device-key)",
    )
    media: Literal["audio", "video"] = "audio"

    @field_validator("device_key")
    @classmethod
    def _check_device_key(cls, value):
        return _device_key(value)


class TokenReq(BaseModel):
    device_key: str
    media: Optional[Literal["audio", "video"]] = None

    @field_validator("device_key")
    @classmethod
    def _check_device_key(cls, value):
        return _device_key(value)


# A relay refreshes its key file every 10 minutes and a rotated key is
# published an hour before it signs, so a minute of caching costs nothing.
_KEYS_CACHE_CONTROL = "public, max-age=60"


def get_calls_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(tags=["calls"])
    auth = JWTBearer(engine, jwt_secret, jwt_algorithm)

    async def _minter(session, user: User, device_key: str, media: str):
        """Everything a token needs, read before any call lock is taken
        (reading a setting commits): returns ``mint(call)``, which signs in
        memory. Refuses at once when calls are off or no key may sign, so an
        accept never commits without a token to show for it."""
        settings = await calls.call_settings(session)
        if not settings["enabled"]:
            raise calls.CallError(ErrorCode.CallUnavailable, "Calls are off")
        mint = await call_tokens.prepare_minter(
            session, audience=settings["relay_url"], max_members=settings["max_members"]
        )
        subject = str(user.id)
        if user.is_guest:
            from txwtf.core.guests import guest_id_for

            subject = "guest:" + (await guest_id_for(session, user) or "")

        def for_call(call) -> Dict[str, Any]:
            minted = mint(
                call_id=call.id,
                subject=subject,
                name=user.name or user.username,
                guest=bool(user.is_guest),
                device_key=device_key,
                media=media if call.video else "audio",
            )
            return {
                "call": call.id,
                "token": minted["token"],
                "relay_url": settings["relay_url"],
                "expires": minted["expires"],
            }

        return for_call

    async def _me(session, payload) -> User:
        user = await session.get(User, payload["user_id"])
        if user is None:
            raise HTTPException(status_code=401, detail="Unknown user")
        return user

    async def _charge_calls_start(user: User) -> None:
        # Per user, not per address: 10 a minute, 3 for a guest.
        from txwtf.core import ratelimit as rl

        policy = rl.get_policy("calls_start_guest" if user.is_guest else "calls_start")
        decision = await rl.check_rate_limit("user:{}".format(user.id), policy)
        if not decision.allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many calls started; try again shortly",
                headers=decision.headers,
            )

    @router.get("/config", summary="Whether calls are on, and the relay")
    async def call_config() -> Dict[str, Any]:
        """``{enabled, allow_anonymous, relay_url, max_members}``. No login."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            settings = await calls.call_settings(session)
        return {
            k: settings[k]
            for k in ("enabled", "allow_anonymous", "relay_url", "max_members")
        }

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

    @router.post("", summary="Start a call")
    async def start_call(
        body: StartCallReq,
        request: Request,
        token_payload: Annotated[dict, Depends(auth)],
    ) -> Dict[str, Any]:
        """Start a call in a conversation and ring its other members on every
        device. If the conversation already has a live call, it is returned.
        Refused as a whole with 403 CallUnavailable, with no reason given."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                me = await _me(session, token_payload)
                await _charge_calls_start(me)
                call, created = await calls.start_call(
                    session,
                    me,
                    body.conversation_id,
                    body.video,
                    request,
                    token_payload.get("uuid"),
                )
                return {**await calls.call_view(session, call), "created": created}

    @router.get("", summary="My calls")
    async def list_calls(
        token_payload: Annotated[dict, Depends(auth)],
        live: bool = False,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """With ``live=1``, the calls ringing the caller or that it is in;
        otherwise its most recent calls."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if live:
                rows = await calls.live_calls_for(session, token_payload["user_id"])
            else:
                rows = await calls.recent_calls_for(
                    session, token_payload["user_id"], max(1, min(limit, 200))
                )
            return {"calls": await calls.call_views(session, rows)}

    @router.get("/{call_id}", summary="A call I'm a member of")
    async def get_call(
        call_id: str, token_payload: Annotated[dict, Depends(auth)]
    ) -> Dict[str, Any]:
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                call, _ = await calls._require_member(
                    session, call_id, token_payload["user_id"]
                )
                return await calls.call_view(session, call)

    @router.post("/{call_id}/accept", summary="Accept a call on this device")
    async def accept_call(
        call_id: str,
        body: AcceptReq,
        token_payload: Annotated[dict, Depends(auth)],
    ) -> Dict[str, Any]:
        """Returns ``{call, token, relay_url, expires}``. ``device_key`` is
        this device's key for the relay; ``media`` the most it will send
        (``audio`` on an audio call whatever is asked)."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                me = await _me(session, token_payload)
                mint = await _minter(session, me, body.device_key, body.media)
                _, token = await calls.accept(
                    session, call_id, me, token_payload.get("uuid"), mint
                )
                return token

    @router.post("/{call_id}/decline", summary="Decline a call on every device")
    async def decline_call(
        call_id: str, token_payload: Annotated[dict, Depends(auth)]
    ) -> Dict[str, Any]:
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                me = await _me(session, token_payload)
                call = await calls.decline(
                    session, call_id, me, token_payload.get("uuid")
                )
                return await calls.call_view(session, call)

    @router.post("/{call_id}/leave", summary="Leave a call")
    async def leave_call(
        call_id: str, token_payload: Annotated[dict, Depends(auth)]
    ) -> Dict[str, Any]:
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                me = await _me(session, token_payload)
                call = await calls.leave(session, call_id, me)
                return await calls.call_view(session, call)

    @router.post("/{call_id}/token", summary="A new token for a call I'm in")
    async def call_token(
        call_id: str,
        body: TokenReq,
        token_payload: Annotated[dict, Depends(auth)],
    ) -> Dict[str, Any]:
        """For a member still in the call, on the device (session) that
        accepted, which lost its link; it must still be in the conversation."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                me = await _me(session, token_payload)
                call, mine = await calls._require_member(session, call_id, me.id)
                media = body.media or ("video" if call.video else "audio")
                mint = await _minter(session, me, body.device_key, media)
                _, member_ids = await calls.conversation_members(
                    session, call.conversation_id
                )
                if me.id not in member_ids:
                    raise calls.CallError(ErrorCode.CallNotFound, "No such call")
                call = await calls.get_call(session, call_id)
                await session.refresh(call)
                mine = await calls.member(session, call_id, me.id)
                if (
                    call.state == calls.CallState.ENDED.value
                    or mine.state != calls.CallMemberState.ACCEPTED.value
                ):
                    raise calls.CallError(
                        ErrorCode.CallEnded, "You aren't in this call"
                    )
                if mine.session_uuid != token_payload.get("uuid"):
                    raise calls.CallError(
                        ErrorCode.CallBusy, "You're in this call on another device"
                    )
                return mint(call)

    return router
