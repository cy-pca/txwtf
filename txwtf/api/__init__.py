from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from collections import defaultdict, deque
import logging
import os
import sys
import time
from typing import Any, Union, List, Dict, Optional, Tuple
from typing_extensions import Annotated
from sqlmodel import select
from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect

from decouple import config

from fastapi import APIRouter, FastAPI, Body, Depends, HTTPException, Request, Header
from fastapi import Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from sqlalchemy.ext.asyncio import AsyncEngine

import txwtf.core
import txwtf.cvc
from txwtf.core.bank import Bank
from txwtf.core.mkt import MARKET_FEE, Market
from txwtf.core.loan import LoanService, InterestType, LoanStatus, LoanOfferStatus
from txwtf.core import (
    gen_secret,
    decode_jwt,
    authorized_session_verify,
    register_user,
    set_setting,
    request_compat,
    execute_login,
    execute_oidc_login,
    verify_login_2fa,
    execute_logout,
    get_user,
    authorize_database_session,
    authorized_sessions,
    authorized_session_deactivate,
    get_site_logo,
    set_site_logo,
    get_site_logo_small,
    set_site_logo_small,
    get_site_logo_file_id,
    set_site_logo_file_id,
    get_site_logo_small_file_id,
    set_site_logo_small_file_id,
    get_login_hero_file_id,
    set_login_hero_file_id,
    get_login_hero_url,
    set_login_hero_url,
    get_site_title,
    set_site_title,
    get_site_description,
    set_site_description,
    get_default_admin_group,
    set_default_admin_group,
    get_default_admin_group_description,
    set_default_admin_group_description,
    get_default_avatar,
    set_default_avatar,
    get_default_card_image,
    set_default_card_image,
    get_default_header_image,
    set_default_header_image,
    get_password_special_symbols,
    set_password_special_symbols,
    get_password_min_length,
    set_password_min_length,
    get_password_max_length,
    set_password_max_length,
    get_password_special_symbols_enabled,
    set_password_special_symbols_enabled,
    get_password_min_length_enabled,
    set_password_min_length_enabled,
    get_password_max_length_enabled,
    set_password_max_length_enabled,
    get_password_digit_enabled,
    set_password_digit_enabled,
    get_password_upper_enabled,
    set_password_upper_enabled,
    get_password_lower_enabled,
    set_password_lower_enabled,
    get_default_user_group,
    set_default_user_group,
    get_default_user_group_description,
    set_default_user_group_description,
    get_email_validate_deliverability_enabled,
    set_email_validate_deliverability_enabled,
    get_site_setting,
    set_site_setting,
    get_system_timezone,
    set_system_timezone,
    get_background_mode,
    set_background_mode,
    get_background_attachment_id,
    set_background_attachment_id,
    get_background_attachment_fit,
    set_background_attachment_fit,
    get_background_videos_ids,
    set_background_videos_ids,
    get_background_videos_fit,
    set_background_videos_fit,
    get_background_videos_cycle,
    set_background_videos_cycle,
    get_background_settings,
    set_user_manual_status,
    get_public_user_status,
    update_user_status,
    update_user_activity,
    resolve_user_avatar_url,
    resolve_user_card_image_url,
    resolve_user_header_image_url,
    resolve_user_profile_bg_url,
    remote_addr,
)
from txwtf.core.db import (
    get_engine,
    init_db,
    get_session,
    SYSTEM_USER_ID,
    ensure_system_user,
    reset_db,
)
from txwtf.core.defaults import (
    DEFAULT_JWT_ALGORITHM,
    CORS_ORIGINS,
    ACTIVITY_EXCLUDED_ENDPOINTS,
    GUESTS_IDLE_JOB_INTERVAL_SECONDS,
    RETENTION_SWEEP_INTERVAL_SECONDS,
)
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.errors import (
    TXWTFError,
    CountryRefusedError,
    AuthorizedSessionError,
    PermissionError,
    InviteError,
)
from txwtf.core import invites as invite_service
from txwtf.core.model import (
    User,
    UserEmblem,
    UserStatus,
    AuthorizedSession,
    Group,
    GroupAssociation,
    GroupPermission,
    BankAccount,
    LedgerEntry,
    LimitOrder,
    Loan,
    LoanOffer,
    LoanPayment,
    RequestLog,
    DepositAddress,
    ExternalDeposit,
    ExternalWithdrawal,
    UserWalletSettings,
    WalletConfig,
    WithdrawalStatus,
)
from txwtf.api.model import (
    ResponseSchema,
    InfoSchema,
    Registration,
    Login,
    LoginChallengeResponse,
    LoginResponse,
    LoginTwoFactorReq,
    OIDCLoginReq,
    GroupCreate,
    GroupAssociationReq,
    SetGroupAdminReq,
    SetUserAdminReq,
    SetUserPasswordReq,
    ChangeOwnPasswordReq,
    UserUpdateReq,
    CurrencyDescReq,
    CurrencyCreateReq,
    CurrencyDecimalPrecisionReq,
    CurrencyMaxIssuanceReq,
    BankAccountsAllowNegativeReq,
    BankAccountTransferReq,
    AddGroupPermissionReq,
    GroupDescSetReq,
    MarketLimitOrderReq,
    MarketCancelLimitOrderReq,
    MarketMarketOrderReq,
    UrlResponseSchema,
    SystemLogEntry,
    SystemLogResponse,
    UserListEntry,
    UserListResponse,
    UserProfileResponse,
    UserEmblemInfo,
    GroupMembershipInfo,
    LoanOfferCreateReq,
    LoanOfferCancelReq,
    LoanAcceptOfferReq,
    LoanPaymentReq,
    LoanForgiveReq,
    LoanOfferResponse,
    LoanResponse,
    LoanPaymentResponse,
    LoanSummaryResponse,
    ExchangeStatsResponse,
    TransferStatsResponse,
    ApiStatsResponse,
    UserStatsResponse,
    UserDetailStatsResponse,
    RetentionSettingResponse,
    RetentionSettingsResponse,
    RetentionStatsResponse,
    RetentionStatsDataType,
    PurgeResultDataType,
    PurgeAllResponse,
    RetentionSettingSetRequest,
    RetentionJobStatusResponse,
    RetentionJobConfigRequest,
    StatsJobStatusResponse,
    StatsJobConfigRequest,
    ExportDataRequest,
    BackgroundSettingsResponse,
    UserStatusUpdateRequest,
    UserStatusResponse,
    EmailSettingsResponse,
    EmailSettingsUpdateRequest,
    EmailTestResponse,
    EmailTestSendRequest,
    PasswordResetRequestReq,
    PasswordResetConfirmReq,
    EmailVerificationRequest,
    EmailVerificationResponse,
    EmailVerificationSendResponse,
    NotificationEmailJobStatusResponse,
    NotificationEmailJobConfigRequest,
    InviteCodeResponse,
    InviteCodeListResponse,
    InviteCodeCreateRequest,
    InviteCodeUseResponse,
    InviteCodeUsesResponse,
    InviteCodeStatsResponse,
    InviteCodeValidateResponse,
    InviteOnlyModeResponse,
    InviteOnlyModeRequest,
    DepositAddressResponse,
    DepositHistoryEntry,
    DepositHistoryResponse,
    WithdrawalRequest,
    WithdrawalResponse,
    WithdrawalHistoryResponse,
    Withdrawal2FARequest,
    FeeEstimateResponse,
    WalletSettingsRequest,
    WalletSettingsResponse,
    WalletStatusResponse,
    WalletConfigRequest,
    WalletConfigResponse,
    WalletJobStatusResponse,
    WalletReserveResponse,
)
from txwtf.core.stats import (
    get_exchange_stats,
    get_transfer_stats,
    get_api_stats,
    get_user_stats,
    get_user_detail_stats,
)
from txwtf.core.jobs import (
    get_stats_job_manager,
    get_wallet_job_manager,
)
from txwtf.core.wallet.deposit import get_or_create_deposit_address
from txwtf.core.wallet.withdrawal import (
    create_withdrawal_request,
    cancel_withdrawal,
    verify_withdrawal_2fa,
    approve_withdrawal,
    reject_withdrawal,
    get_user_wallet_settings,
)
from txwtf.core.wallet.admin import (
    get_wallet_status as get_wallet_admin_status,
    load_wallet_file,
    unload_wallet_file,
    backup_wallet,
    export_wallet_keys,
    import_wallet_keys,
    update_wallet_config as update_wallet_config_record,
    get_wallet_reserve_snapshot,
)
from txwtf.core.wallet.fees import estimate_withdrawal_fee
from txwtf.core.wallet import get_wallet_config
from txwtf.api.country_policy import (
    CountryPolicyMiddleware,
    country_refused_handler,
)
from txwtf.api.ratelimit import RateLimitMiddleware
from txwtf.api.guests import guest_merge_offer, guest_refused, guest_route_allowed
from txwtf.core.call_presence import in_call_for_viewer
from txwtf.core.retention import (
    RETENTION_DATA_TYPES,
    get_retention_setting,
    set_retention_setting,
    get_retention_enabled,
    set_retention_enabled,
    get_all_retention_settings,
    get_retention_stats,
    purge_old_data,
    purge_all_old_data,
    export_data,
    get_retention_job_manager,
)
from txwtf.version import version as txwtf_version

import uvicorn

logger = logging.getLogger(__name__)


# Maximum number of rows any paginated list endpoint will return regardless of
# the client-supplied ``limit``. Prevents unbounded queries (memory/DoS) when a
# caller passes an absurdly large limit.
MAX_PAGE_LIMIT = 200
# Export endpoints legitimately return larger result sets, but still must be
# bounded so a client cannot request an effectively unlimited dump.
MAX_EXPORT_LIMIT = 10000


class SecureUploadStaticFiles(StaticFiles):
    """``StaticFiles`` subclass that neutralizes inline execution of uploads.

    The uploads directory holds untrusted, user-supplied files. Serving them
    from the application origin while letting the browser sniff and render them
    inline is a stored-XSS vector (``.html``/``.svg``/etc. execute in the app's
    security context) and exposes private files to anyone who can reach a path.

    Every response therefore forces, regardless of file extension:

      * ``Content-Disposition: attachment``        -> download, never render
      * ``X-Content-Type-Options: nosniff``         -> no MIME sniffing
      * ``Content-Security-Policy: default-src 'none'; sandbox``
                                                    -> no script/plugin exec

    Private files (``UserFile.is_private``) are also access-checked: given
    the app's ``engine``, the mount looks up the file a path belongs to, and
    serves a private one only with a valid signature from
    :mod:`txwtf.core.upload_access` in the query string. The API hands signed
    URLs only to callers it has authorized for the file. A path whose file
    record is soft-deleted is not served. Paths with no file record (site
    assets written straight to disk) are served as before.
    """

    def __init__(self, *args, engine=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._engine = engine

    async def _may_serve(self, path: str, scope) -> bool:
        from urllib.parse import parse_qs

        from sqlalchemy import or_

        from txwtf.core import upload_access
        from txwtf.core.model import UserFile

        key = path.replace(os.sep, "/")
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            rows = (
                await session.exec(
                    select(UserFile.is_private, UserFile.deleted).where(
                        or_(
                            UserFile.storage_key == key,
                            UserFile.preview_storage_key == key,
                        )
                    )
                )
            ).all()
        if not rows:
            return True
        live = [is_private for is_private, deleted in rows if not deleted]
        if not live:
            return False
        if not any(live):
            return True
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        return upload_access.signature_valid(
            key,
            (query.get("exp") or [None])[0],
            (query.get("sig") or [None])[0],
        )

    async def get_response(self, path, scope):
        if self._engine is not None and not await self._may_serve(path, scope):
            # The same answer as a missing file, so a path does not reveal
            # whether a private file exists there.
            raise StarletteHTTPException(status_code=404)
        response = await super().get_response(path, scope)
        response.headers["Content-Disposition"] = "attachment"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response


# Rate limiting for every endpoint, including the authentication surfaces,
# lives in txwtf.api.ratelimit.RateLimitMiddleware (registered in create_app
# below). It supersedes the per-IP auth-only limiter that used to sit here:
# the middleware covers all routes rather than four, resolves the client
# address through a trusted-proxy walk instead of trusting a client-supplied
# X-Forwarded-For, adds a per-account budget charged on failed attempts, and
# returns Retry-After. See docs/RATE_LIMITING.md.


def copy_doc(copy_func):
    """Copies the doc string of the given function to another.
    This function is intended to be used as a decorator.

    .. code-block:: python3

        def foo():
            '''This is a foo doc string'''
            ...

        @copy_doc(foo)
        def bar():
            ...
    """

    def wrapped(func):
        func.__doc__ = copy_func.__doc__
        return func

    return wrapped


def _scrub_password(user: User) -> User:
    """Blank ``user.password`` for a response without ever writing it back.

    A ``User`` read in a live session is the database row: setting
    ``password = ""`` on it marks it dirty, and the next flush of that session
    -- any helper that commits, such as one that lazily creates a default
    setting -- stores the empty hash, after which the account can never sign
    in with its password again. So the object is detached first, and only the
    detached copy is blanked. Safe to call on an object that is already
    detached.
    """
    state = sa_inspect(user)
    if state.session is not None:
        state.session.expunge(user)
    user.password = ""
    return user


class JWTBearer(HTTPBearer):
    def __init__(
        self,
        engine: AsyncEngine,
        jwt_secret: str,
        jwt_algorithm: str = DEFAULT_JWT_ALGORITHM,
        auto_error: bool = True,
    ):
        super(JWTBearer, self).__init__(auto_error=auto_error)
        self._engine = engine
        self._jwt_secret = jwt_secret
        self._jwt_algorithm = jwt_algorithm

    async def __call__(self, request: Request):
        credentials: HTTPAuthorizationCredentials = await super(
            JWTBearer, self
        ).__call__(request)

        if not credentials.scheme == "Bearer":
            raise HTTPException(
                status_code=403, detail="Invalid authentication scheme."
            )

        try:
            payload = await self.verify_jwt(credentials.credentials)
        except TXWTFError as e:
            code, msg = e.args
            raise HTTPException(
                status_code=401, detail="{} ({})".format(msg, code.name)
            )
        # A guest (txwtf.core.guests) may use only the routes made for it;
        # every account route refuses it.
        if payload.get("guest") and not guest_route_allowed(
            request.method, request.scope.get("path", "")
        ):
            raise guest_refused()
        # The request log (RequestLoggingMiddleware) reads the user from the
        # scope, which the router shares with the middleware.
        request.scope["user_id"] = payload.get("user_id")
        return payload

    async def verify_jwt(self, jwtoken: str):
        payload = decode_jwt(self._jwt_secret, self._jwt_algorithm, jwtoken)
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            user = await authorized_session_verify(
                session, payload["uuid"], self._jwt_secret
            )
        payload["guest"] = bool(user is not None and user.is_guest)
        return payload


class JWTBearerOptional(JWTBearer):
    """
    Optional JWT authentication.

    Returns None if no token is provided, otherwise validates the token
    and returns the payload.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        jwt_secret: str,
        jwt_algorithm: str = DEFAULT_JWT_ALGORITHM,
    ):
        super().__init__(engine, jwt_secret, jwt_algorithm, auto_error=False)

    async def __call__(self, request: Request):
        credentials: HTTPAuthorizationCredentials = await super(
            JWTBearer, self
        ).__call__(request)

        if credentials is None:
            return None

        if credentials.scheme != "Bearer":
            return None

        try:
            payload = await self.verify_jwt(credentials.credentials)
        except TXWTFError:
            return None
        except Exception:
            return None
        # A guest is anonymous on a route that isn't made for guests.
        if payload.get("guest") and not guest_route_allowed(
            request.method, request.scope.get("path", "")
        ):
            return None
        return payload


class FrontendNoCacheMiddleware:
    """Force browsers to revalidate frontend assets on every request.

    Without this a user can be left holding a stale api.js / app.js /
    index.html after a deploy, which shows up as "function is not defined"
    when the HTML has been updated to call a method only the newer JS has.
    ETag keeps the round-trip cheap -- mostly 304s -- so revalidating costs
    little.

    Raw ASGI, like the other middleware here, rather than the
    ``@app.middleware("http")`` decorator. That decorator wraps the handler in
    starlette's ``BaseHTTPMiddleware``, which runs the downstream app inside an
    anyio task group plumbed over memory streams. Two consequences, both of
    which bit us:

    * Any exception from downstream surfaces as
      ``BaseExceptionGroup: unhandled errors in a TaskGroup``, burying the
      actual error under stream-plumbing frames. That is precisely the shape
      of the flaky federation failures -- the real cause was unreadable.
    * The wrapper is itself a source of errors under concurrency, when the
      downstream task finishes in an order the memory stream does not expect.

    Every request went through it, since this was the outermost user
    middleware, so both applied to the whole API.
    """

    _PREFIXES = ("/static/js/", "/static/css/", "/app/")
    _EXACT = ("/app", "/", "/static/config.json")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not (path in self._EXACT or path.startswith(self._PREFIXES)):
            await self.app(scope, receive, send)
            return

        async def send_with_no_cache(message):
            if message["type"] == "http.response.start":
                message = dict(message)
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-cache, must-revalidate"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_no_cache)


class RequestLoggingMiddleware:
    """Middleware to log API requests and WebSocket sessions for statistics.

    Rows go to a :class:`txwtf.core.request_log.RequestLogWriter`, which writes
    them in batches, so logging costs a list append on the request path. Each
    row has the client's real address (the rate limiter's trusted-proxy rule,
    not the proxy's), its country (a cached GeoIP lookup; country only), the
    request and response sizes, and the user when a bearer token named one.
    A WebSocket session is one row, method ``WS``, with its duration as the
    response time and 101 (accepted) or 403 (refused) as its status.
    """

    def __init__(self, app, engine: AsyncEngine, writer=None):
        self.app = app
        self.engine = engine
        self.writer = writer

    @staticmethod
    def _header(scope, name: bytes) -> Optional[str]:
        for key, value in scope.get("headers") or ():
            if key == name:
                return value.decode("latin-1")
        return None

    def _client(self, scope) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        from txwtf.core import geo
        from txwtf.core.ratelimit import client_identity
        from txwtf.core.request_log import client_region

        peer = (scope.get("client") or (None,))[0]
        addr = client_identity(peer, self._header(scope, b"x-forwarded-for"))
        if addr == "unknown":
            return None, None, None
        try:
            country = geo.country_code(addr)
        except Exception:
            country = None
        return addr[:256], country, client_region(addr)

    def _record(self, scope, **fields) -> None:
        if self.writer is None:
            return
        from txwtf.core import country_policy as cp
        from txwtf.core.request_log import connection_tls

        path = scope.get("path", "") or ""
        addr, country, region = self._client(scope)
        user_agent = self._header(scope, b"user-agent")
        referrer = self._header(scope, b"referer")
        # The matched route's path template, for the traffic series' group
        # label (scope["route"] is set by the router; absent when nothing
        # matched or the request was refused before routing).
        route = getattr(scope.get("route"), "path", None)
        # A login the country policy refused is raised inside the login and
        # answered with a 403 here, not by the policy's middleware.
        if (
            "_refusal" not in fields
            and scope.get(cp.SCOPE_REFUSED)
            and not scope.get(cp.SCOPE_EXEMPT)
            and fields.get("status_code") == 403
        ):
            fields["_refusal"] = "country"
        self.writer.record(
            _route=route if isinstance(route, str) else None,
            _region=region,
            _tls=connection_tls(scope),
            endpoint=path[:256] or None,
            user_id=scope.get("user_id"),
            user_agent=user_agent[:512] if user_agent else None,
            referrer=referrer[:512] if referrer else None,
            remote_addr=addr,
            geo_country_code=country,
            **fields,
        )

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "") or ""
        # Static files and the root page aren't API traffic.
        if path.startswith("/static") or path == "/":
            await self.app(scope, receive, send)
            return

        import time

        start_time = time.time()
        status_code = 101 if kind == "websocket" else 200
        response_size = 0
        request_size = 0

        async def receive_wrapper():
            nonlocal request_size
            message = await receive()
            if message["type"] == "http.request":
                request_size += len(message.get("body", b"") or b"")
            elif message["type"] == "websocket.receive":
                request_size += len(
                    message.get("bytes") or (message.get("text") or "").encode()
                )
            return message

        async def send_wrapper(message):
            nonlocal status_code, response_size
            mtype = message["type"]
            if mtype == "http.response.start":
                status_code = message.get("status", 200)
            elif mtype == "http.response.body":
                response_size += len(message.get("body", b"") or b"")
            elif mtype == "websocket.send":
                response_size += len(
                    message.get("bytes") or (message.get("text") or "").encode()
                )
            elif mtype == "websocket.accept":
                accepted["seen"] = True
                if traffic is not None:
                    traffic.ws_opened()
            elif mtype == "websocket.close" and not accepted["seen"]:
                # Closed before (or instead of) being accepted: refused.
                status_code = 403
            await send(message)

        accepted = {"seen": False}
        traffic = getattr(self.writer, "traffic", None)
        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            if accepted["seen"] and traffic is not None:
                traffic.ws_closed()
            try:
                self._record(
                    scope,
                    method="WS" if kind == "websocket" else scope.get("method", "GET"),
                    status_code=status_code,
                    response_time_ms=(time.time() - start_time) * 1000,
                    request_size=request_size,
                    response_size=response_size,
                )
                if self.writer is not None and self.writer.write_through:
                    await self.writer.flush()
            except Exception as e:
                # Don't fail requests due to logging errors
                logger.warning(f"Failed to log request: {e}")


class UserActivityMiddleware:
    """Middleware to track user activity for status updates."""

    def __init__(self, app, engine: AsyncEngine, jwt_secret: str):
        self.app = app
        self.engine = engine
        self.jwt_secret = jwt_secret

    async def _get_excluded_prefixes(self) -> list:
        """The excluded endpoint prefixes. Settings are read from memory (LC2),
        so this reads them each time and sees a change at once; it used to cache
        them for the process's lifetime."""
        try:
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
                from txwtf.core import get_activity_excluded_endpoints

                return await get_activity_excluded_endpoints(session)
        except Exception:
            # Fallback to defaults
            return [
                e.strip() for e in ACTIVITY_EXCLUDED_ENDPOINTS.split(",") if e.strip()
            ]

    def _is_excluded_path(self, path: str, excluded: list) -> bool:
        """Check if the path should be excluded from activity tracking."""
        for prefix in excluded:
            if path.startswith(prefix):
                return True
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        await self.app(scope, receive, send)

        # After request, check if we should update activity
        path = scope.get("path", "")
        user_id = scope.get("user_id", None)

        if user_id:
            # Check if this endpoint is excluded
            excluded = await self._get_excluded_prefixes()
            if not self._is_excluded_path(path, excluded):
                try:
                    async with get_session(
                        self.engine, user_id=SYSTEM_USER_ID
                    ) as session:
                        from txwtf.core import update_user_activity

                        await update_user_activity(session, user_id)
                except Exception as e:
                    # Don't fail requests due to activity tracking errors
                    logger.debug(f"Failed to update user activity: {e}")


@asynccontextmanager
async def map_txwtf_errors(default_status_code=400, code_map=None):

    default_code_map = {
        ErrorCode.BankAccountInvalidAmount: 400,
        ErrorCode.BankAccountDisabled: 401,
        ErrorCode.BankAccountNegativeBalanceDenied: 400,
        ErrorCode.BankAccountNegativeBalanceLimitExceeded: 400,
        ErrorCode.BankAccountNegativeBalanceDenied: 400,
        ErrorCode.BankAccountNegativeBalanceLimitExceeded: 400,
        ErrorCode.AccessDenied: 401,
        # Social errors
        ErrorCode.PostNotFound: 404,
        ErrorCode.PostAccessDenied: 403,
        ErrorCode.PostPromotionNotAuthor: 403,
        ErrorCode.PostPromotionNotFound: 404,
        ErrorCode.DMMessageNotFound: 404,
        ErrorCode.ConversationNotFound: 404,
        ErrorCode.ConversationAccessDenied: 403,
        ErrorCode.E2EEConversationBridged: 409,
        ErrorCode.E2EEConversationEncrypted: 409,
        ErrorCode.E2EEConversationHasGuest: 409,
        # A guest on something only an account may do (CALLS_AND_GUESTS.md).
        ErrorCode.GuestNotAllowed: 403,
        # Wallet errors
        ErrorCode.WalletUnsupportedOperation: 422,
    }
    # A caller-supplied map EXTENDS the defaults rather than replacing them,
    # so a route can add e.g. a 503 for one code without losing the 401 for
    # AccessDenied.
    if code_map:
        code_map = {**default_code_map, **code_map}
    else:
        code_map = default_code_map

    try:
        yield
    except CountryRefusedError:
        # Answered by country_refused_handler, with the country in the body.
        raise
    except TXWTFError as e:
        code, msg = e.args

        status_code = default_status_code
        if code in code_map:
            status_code = code_map[code]

        raise HTTPException(
            status_code=status_code, detail="{} ({})".format(msg, code.name)
        )
    except ValueError as e:
        # Handle ValueError as a 400 Bad Request
        raise HTTPException(status_code=400, detail=str(e))


def get_user_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["user"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.post(
        "/register",
        response_model=User,
    )
    @copy_doc(register_user)
    async def register(
        user: Registration,
        request: Request,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> User:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                new_user = await register_user(
                    session,
                    user.username,
                    user.password,
                    user.verify_password,
                    user.name,
                    user.email,
                    request_compat(request, user_agent),
                    add_user_to_default_group=user.add_user_to_default_group,
                    invite_code=user.invite_code,
                )

                # Best-effort: auto-provision a Mail-in-a-Box mailbox
                # at ``<username>@<default_domain>`` if the user opted
                # in on the registration form. A failure here (MiaB
                # unreachable, domain not configured, name collision,
                # …) MUST NOT roll back the registration itself.
                if user.auto_create_mailbox:
                    try:
                        from txwtf.core.mailinabox import (
                            get_miab_config_from_settings,
                        )
                        from txwtf.api.admin_mail import _provision_account
                        from txwtf.core.model import EmailAddressType

                        cfg = await get_miab_config_from_settings(session)
                        if cfg.configured and cfg.default_domain:
                            await _provision_account(
                                session,
                                cfg,
                                email=(
                                    f"{new_user.username}@" f"{cfg.default_domain}"
                                ).lower(),
                                owner_user_id=new_user.id,
                                password=None,
                                quota_mb=None,
                                address_type=(EmailAddressType.PRIMARY.value),
                            )
                        else:
                            logger.info(
                                "Skipping auto-provision for %s: "
                                "Mail-in-a-Box is not configured",
                                new_user.username,
                            )
                    except Exception as exc:
                        logger.warning(
                            "Auto-provisioning mailbox for %s failed: %s",
                            new_user.username,
                            exc,
                        )

                # response_model=User would otherwise serialize the new hash.
                return _scrub_password(new_user)

    def _login_response(
        user: User,
        token_payload: Dict[str, Any],
        guest_merge: Optional[Dict[str, Any]] = None,
    ) -> LoginResponse:
        expires = datetime.fromtimestamp(token_payload["expires"])
        return LoginResponse(
            # LoginResponse.user is the table model, so without this every
            # login handed the client the stored scrypt hash.
            user=_scrub_password(user),
            expires=expires,
            token=token_payload["token"],
            session_uuid=token_payload["uuid"],
            force_password_change=user.force_password_change or False,
            guest_merge=guest_merge,
        )

    async def _merge_offer(guest_token: Optional[str], user: User):
        # A guest the client was signed in as (txwtf.core.guests): what
        # POST /guest/merge would move, when merging is offered.
        return await guest_merge_offer(
            engine, guest_token, jwt_secret, jwt_algorithm, user.id
        )

    @router.post(
        "/login",
        response_model=Union[LoginResponse, LoginChallengeResponse],
        summary="Log in",
        description=(
            "Returns a token on success. If the account has the emailed "
            "second factor turned on, a correct password instead returns "
            '``{"two_factor_required": true, "method": "email", '
            '"challenge": ..., "expires_in": 300}`` (no token, no user) '
            "and the login is finished with POST /user/login/2fa."
        ),
    )
    @copy_doc(execute_login)
    async def login(
        login: Login,
        request: Request,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user, token_payload = await execute_login(
                    session,
                    login.username,
                    login.password,
                    jwt_secret,
                    jwt_algorithm,
                    request_compat(request, user_agent),
                    login.expire_delta,
                )
        if token_payload.get("two_factor_required"):
            # Deliberately NOT the user object: nothing about the account
            # leaves the server until the emailed code has been presented.
            return LoginChallengeResponse(
                challenge=token_payload["challenge"],
                expires_in=token_payload["expires_in"],
                method=token_payload.get("method", "email"),
            )
        return _login_response(
            user, token_payload, await _merge_offer(login.guest_token, user)
        )

    @router.post(
        "/login/2fa",
        response_model=LoginResponse,
        summary="Finish a two-factor login",
        description=(
            "Second step of a login that returned ``two_factor_required``. "
            "Submit the challenge handle and the 6-digit code that was "
            "emailed; on success the response is identical to a normal "
            "login. Wrong, expired, burned (5 attempts), reused or unknown "
            "challenges all fail with the same generic 400."
        ),
    )
    async def login_2fa(
        body: LoginTwoFactorReq,
        request: Request,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user, token_payload = await verify_login_2fa(
                    session,
                    body.challenge,
                    body.code,
                    jwt_secret,
                    jwt_algorithm,
                    request_compat(request, user_agent),
                )
        return _login_response(
            user, token_payload, await _merge_offer(body.guest_token, user)
        )

    @router.post(
        "/login/oidc",
        response_model=LoginResponse,
        summary="Log in with an OIDC access token",
        description=(
            "Exchange an access token issued by THIS deployment's OIDC "
            "provider (sent as ``Authorization: Bearer <access_token>``) for "
            "an API session. The response is identical to a password login. "
            "The token must carry the ``txwtf.api`` scope, which only "
            "first-party clients can obtain. This is how users without a "
            "local password, such as people signed in from a peer instance, "
            "use the API. 401 for an unknown, expired or revoked token; 403 "
            "for one without the scope or from a client that is not "
            "first-party."
        ),
    )
    async def login_oidc(
        request: Request,
        body: Optional[OIDCLoginReq] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ):
        from txwtf.core.oidc_flow import API_SCOPE, OIDCFlowError

        def _refuse(error: str, description: str, status_code: int):
            # RFC 6750 §3: the challenge says why, so a client can tell "sign
            # in again" (invalid_token) from "this app may not do this"
            # (insufficient_scope).
            challenge = f'Bearer error="{error}"'
            if error == "insufficient_scope":
                challenge += f', scope="{API_SCOPE}"'
            return JSONResponse(
                status_code=status_code,
                content={"detail": description, "error": error},
                headers={
                    "WWW-Authenticate": challenge,
                    "Cache-Control": "no-store",
                },
            )

        auth = request.headers.get("authorization") or ""
        scheme, _, raw_token = auth.partition(" ")
        if scheme.lower() != "bearer" or not raw_token.strip():
            return _refuse("invalid_request", "An OIDC access token is required", 401)
        expire_delta = body.expire_delta if body is not None else None
        try:
            async with map_txwtf_errors():
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    user, token_payload = await execute_oidc_login(
                        session,
                        raw_token.strip(),
                        jwt_secret,
                        jwt_algorithm,
                        request_compat(request, user_agent),
                        expire_delta,
                    )
        except OIDCFlowError as exc:
            return _refuse(exc.error, exc.description, exc.status_code)
        # The response goes to an application, not to the person, and the
        # stored password hash is nothing it should hold. The session is
        # closed by now, so blanking the detached object cannot reach the
        # database.
        user.password = ""
        return _login_response(
            user,
            token_payload,
            await _merge_offer(body.guest_token if body is not None else None, user),
        )

    @router.post(
        "/logout",
        response_model=ResponseSchema,
    )
    @copy_doc(execute_logout)
    async def logout(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
        user_agent: Annotated[Union[str, None], Header()] = None,
        all: bool = False,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload["user_id"]
                user: User = await txwtf.core.get_user(session, user_id)
                if not all:
                    await execute_logout(
                        session,
                        token_payload["uuid"],
                        jwt_secret,
                        user,
                        request_compat(request, user_agent),
                    )
                else:
                    sessions = await authorized_sessions(
                        session, user_id, True, jwt_secret
                    )
                    for auth_sess in sessions:
                        await execute_logout(
                            session,
                            auth_sess.uuid,
                            jwt_secret,
                            user,
                            request_compat(request, user_agent),
                        )

        return ResponseSchema(message="Successfully logged out")

    @router.post(
        "/password/reset/request",
        response_model=ResponseSchema,
        summary="Request a password reset email",
        description=(
            "Unauthenticated endpoint. Always returns 200 to avoid leaking "
            "which addresses are registered. If the email belongs to an "
            "enabled, verified account, a one-hour reset code is emailed."
        ),
    )
    async def request_password_reset_endpoint(
        request: Request,
        req: PasswordResetRequestReq,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                try:
                    await txwtf.core.request_password_reset(
                        session,
                        req.email,
                        request_compat(request, user_agent),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("password reset request failed: %s", exc)
                return ResponseSchema(
                    message=(
                        "If that email is associated with an account, a "
                        "reset code has been sent."
                    )
                )

    @router.post(
        "/password/reset/confirm",
        response_model=ResponseSchema,
        summary="Complete a password reset with a code",
        description=(
            "Unauthenticated endpoint. Validates the code emailed by "
            "/user/password/reset/request and sets the new password."
        ),
    )
    async def confirm_password_reset_endpoint(
        request: Request,
        req: PasswordResetConfirmReq,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await txwtf.core.confirm_password_reset(
                    session,
                    req.email,
                    req.code,
                    req.new_password,
                    request_compat(request, user_agent),
                )
                return ResponseSchema(message="Password has been reset.")

    @router.get(
        "/sessions",
        response_model=List[AuthorizedSession],
    )
    @copy_doc(authorized_sessions)
    async def get_sessions(
        verified_only: bool = True,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[AuthorizedSession]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await authorized_sessions(
                    session, token_payload["user_id"], verified_only, jwt_secret
                )

    @router.get(
        "/",
        response_model=UserProfileResponse,
    )
    @copy_doc(txwtf.core.get_user)
    async def get_self_user(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UserProfileResponse:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                user_id = token_payload["user_id"]

                # Get user directly
                user_result = await session.exec(select(User).where(User.id == user_id))
                user = user_result.one()
                # Detached before blanking: the helpers below may commit.
                _scrub_password(user)

                # Get group memberships
                memberships = await txwtf.core._get_users_group_memberships(
                    session, user_id
                )

                # Get user emblems
                emblems_result = await session.exec(
                    select(UserEmblem).where(UserEmblem.user_id == user_id)
                )
                emblems = emblems_result.all()

                # Resolve avatar URL from file ID or legacy URL
                resolved_avatar_url = await resolve_user_avatar_url(session, user)

                # Resolve card, header image and profile background URLs
                resolved_card_image_url = await resolve_user_card_image_url(
                    session, user
                )
                resolved_header_image_url = await resolve_user_header_image_url(
                    session, user
                )
                resolved_profile_bg_url = await resolve_user_profile_bg_url(
                    session, user
                )

                return UserProfileResponse(
                    id=user.id,
                    username=user.username,
                    email=user.email,
                    name=user.name,
                    avatar_url=resolved_avatar_url,
                    avatar_file_id=user.avatar_file_id,
                    header_image_url=resolved_header_image_url,
                    header_image_file_id=user.header_image_file_id,
                    header_text=user.header_text,
                    card_image_url=resolved_card_image_url,
                    card_image_file_id=user.card_image_file_id,
                    profile_bg_url=resolved_profile_bg_url,
                    profile_bg_file_id=user.profile_bg_file_id,
                    email_verified=user.email_verified,
                    notification_email_enabled=user.notification_email_enabled,
                    login_2fa_email_enabled=user.login_2fa_email_enabled,
                    description=user.description,
                    enabled=user.enabled,
                    created_time=user.created_time,
                    last_login=user.last_login,
                    last_login_country=user.last_login_country,
                    timezone=user.timezone,
                    timezone_source=user.timezone_source,
                    view_count=user.view_count,
                    post_count=user.post_count,
                    status=user.status,
                    is_admin=user.is_admin,
                    is_guest=bool(user.is_guest),
                    storage_limit=user.storage_limit,
                    emblems=[
                        UserEmblemInfo(
                            emblem_type=e.emblem_type,
                            name=e.name,
                            icon=e.icon,
                            color=e.color,
                        )
                        for e in emblems
                    ],
                    groups=[
                        GroupMembershipInfo(
                            group_id=m["group_id"],
                            group_name=m["group_name"],
                            is_group_admin=m["is_group_admin"],
                        )
                        for m in memberships
                    ],
                )

    @router.get(
        "/all",
        response_model=Union[User, List[User]],
    )
    @copy_doc(txwtf.core.get_user)
    async def get_user(
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Union[User, List[User]]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_user(
                    session, user_id, username, filter_password=True
                )

    @router.get(
        "/groups",
        response_model=List[Group],
    )
    @copy_doc(txwtf.core.get_users_groups)
    async def get_users_groups(
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[Group]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_users_groups(
                    session,
                    user_id,
                )

    @router.get(
        "/memberships",
        response_model=List[dict],
    )
    @copy_doc(txwtf.core.get_users_group_memberships)
    async def get_users_group_memberships(
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[dict]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_users_group_memberships(
                    session,
                    user_id,
                )

    @router.get(
        "/list",
        response_model=UserListResponse,
    )
    @copy_doc(txwtf.core.get_users_paginated)
    async def get_users_paginated(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        username: Optional[str] = None,
        name: Optional[str] = None,
        email: Optional[str] = None,
        email_domain: Optional[str] = None,
        group_id: Optional[int] = None,
        min_engagement_score: Optional[Decimal] = None,
        max_engagement_score: Optional[Decimal] = None,
        is_monetized: Optional[bool] = None,
        order_by: str = "id",
        order_desc: bool = False,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> UserListResponse:
        # Clamp client-supplied limit to a sane maximum to avoid unbounded queries.
        limit = min(limit, MAX_PAGE_LIMIT)
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                users, total_count = await txwtf.core.get_users_paginated(
                    session,
                    limit=limit,
                    offset=offset,
                    username=username,
                    name=name,
                    email=email,
                    email_domain=email_domain,
                    group_id=group_id,
                    min_engagement_score=min_engagement_score,
                    max_engagement_score=max_engagement_score,
                    is_monetized=is_monetized,
                    order_by=order_by,
                    order_desc=order_desc,
                    filter_password=True,
                )
                return UserListResponse(
                    users=[
                        UserListEntry(
                            id=u.id,
                            username=u.username,
                            email=u.email,
                            name=u.name,
                            avatar_url=u.avatar_url,
                            email_verified=u.email_verified,
                            enabled=u.enabled,
                            created_time=u.created_time,
                            last_login=u.last_login,
                            is_admin=u.is_admin,
                            last_login_country=u.last_login_country,
                            engagement_score=str(u.engagement_score or 0),
                            is_monetized=bool(u.is_monetized),
                        )
                        for u in users
                    ],
                    total_count=total_count,
                    limit=limit,
                    offset=offset,
                )

    @router.get(
        "/profile/{user_id}",
        response_model=UserProfileResponse,
    )
    async def get_user_profile(
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UserProfileResponse:
        """
        Get a user's full profile including their group memberships.

        Permission logic:
        - UserListRead: Can read any user's profile (admin)
        - UserListReadAsGroup: Can only read profiles of users who share at least one group
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Check permissions - try UserListRead first (all users), then UserListReadAsGroup
                can_read_all = False
                can_read_group = False

                try:
                    await authorize_database_session(
                        session, PermissionCode.UserListRead
                    )
                    can_read_all = True
                except txwtf.core.errors.PermissionError:
                    pass

                if not can_read_all:
                    try:
                        await authorize_database_session(
                            session, PermissionCode.UserListReadAsGroup
                        )
                        can_read_group = True
                    except txwtf.core.errors.PermissionError:
                        pass

                if not can_read_all and not can_read_group:
                    raise txwtf.core.errors.PermissionError(
                        ErrorCode.AccessDenied, "No permission to read user profile"
                    )

                # If user can only read group users, verify target is in a shared group
                if can_read_group and not can_read_all:
                    session_user_id = token_payload["user_id"]
                    user_groups = await txwtf.core._get_users_groups(
                        session, session_user_id
                    )
                    shared_group_ids = [g.id for g in user_groups]

                    if len(shared_group_ids) == 0 and user_id != session_user_id:
                        raise txwtf.core.errors.PermissionError(
                            ErrorCode.AccessDenied, "User is not in any shared groups"
                        )

                    # Check if target user is in any of the shared groups
                    target_groups = await txwtf.core._get_users_groups(session, user_id)
                    target_group_ids = [g.id for g in target_groups]

                    if (
                        not any(gid in shared_group_ids for gid in target_group_ids)
                        and user_id != session_user_id
                    ):
                        raise txwtf.core.errors.PermissionError(
                            ErrorCode.AccessDenied, "User is not in any shared groups"
                        )

                # Record profile view (increments view_count for non-self views)
                from txwtf.core.social import record_profile_view

                await record_profile_view(session, user_id, token_payload["user_id"])

                # Get user directly (we already verified permission above)
                user_result = await session.exec(select(User).where(User.id == user_id))
                user = user_result.one()
                # Detached before blanking: the helpers below may commit.
                _scrub_password(user)

                # Get group memberships with admin status using private helper (we already verified permission)
                memberships = await txwtf.core._get_users_group_memberships(
                    session, user_id
                )

                # Get user emblems
                emblems_result = await session.exec(
                    select(UserEmblem).where(UserEmblem.user_id == user_id)
                )
                emblems = emblems_result.all()

                # Resolve avatar URL from file ID or legacy URL
                resolved_avatar_url = await resolve_user_avatar_url(session, user)

                # Resolve card, header image and profile background URLs
                resolved_card_image_url = await resolve_user_card_image_url(
                    session, user
                )
                resolved_header_image_url = await resolve_user_header_image_url(
                    session, user
                )
                resolved_profile_bg_url = await resolve_user_profile_bg_url(
                    session, user
                )

                return UserProfileResponse(
                    id=user.id,
                    username=user.username,
                    email=user.email,
                    name=user.name,
                    avatar_url=resolved_avatar_url,
                    avatar_file_id=user.avatar_file_id,
                    header_image_url=resolved_header_image_url,
                    header_image_file_id=user.header_image_file_id,
                    header_text=user.header_text,
                    card_image_url=resolved_card_image_url,
                    card_image_file_id=user.card_image_file_id,
                    profile_bg_url=resolved_profile_bg_url,
                    profile_bg_file_id=user.profile_bg_file_id,
                    email_verified=user.email_verified,
                    notification_email_enabled=user.notification_email_enabled,
                    login_2fa_email_enabled=user.login_2fa_email_enabled,
                    description=user.description,
                    enabled=user.enabled,
                    created_time=user.created_time,
                    last_login=user.last_login,
                    last_login_country=user.last_login_country,
                    timezone=user.timezone,
                    timezone_source=user.timezone_source,
                    view_count=user.view_count,
                    post_count=user.post_count,
                    status=user.status,
                    is_admin=user.is_admin,
                    is_guest=bool(user.is_guest),
                    storage_limit=user.storage_limit,
                    emblems=[
                        UserEmblemInfo(
                            emblem_type=e.emblem_type,
                            name=e.name,
                            icon=e.icon,
                            color=e.color,
                        )
                        for e in emblems
                    ],
                    groups=[
                        GroupMembershipInfo(
                            group_id=m["group_id"],
                            group_name=m["group_name"],
                            is_group_admin=m["is_group_admin"],
                        )
                        for m in memberships
                    ],
                )

    @router.get(
        "/by-username/{username}",
        response_model=dict,
    )
    async def get_user_by_username(
        username: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        """
        Look up a user by their username.

        Returns basic user info (id, username, name, avatar_url) for use in
        mentions, user lookups, etc.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Find user by username
                stmt = select(User).where(User.username == username)
                result = await session.exec(stmt)
                user = result.first()

                if not user:
                    raise HTTPException(404, "User not found")

                # Resolve avatar URL
                resolved_avatar_url = await resolve_user_avatar_url(session, user)

                return {
                    "id": user.id,
                    "username": user.username,
                    "name": user.name,
                    "avatar_url": resolved_avatar_url,
                }

    @router.put(
        "/update",
        response_model=UserProfileResponse,
    )
    async def update_user(
        request: Request,
        update_req: UserUpdateReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> UserProfileResponse:
        """
        Update a user's profile information.

        Permission logic:
        - UserWrite: Can update any user including password and enabled status (admin)
        - UserWriteSelf: Can update own profile (excluding password and enabled)
        - UserWriteAsGroup: Can update users in shared groups (excluding password and enabled)
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                user = await txwtf.core.update_user(
                    session,
                    user_id=update_req.user_id,
                    name=update_req.name,
                    email=update_req.email,
                    password=update_req.password,
                    avatar_url=update_req.avatar_url,
                    avatar_file_id=update_req.avatar_file_id,
                    header_image_url=update_req.header_image_url,
                    header_image_file_id=update_req.header_image_file_id,
                    header_text=update_req.header_text,
                    card_image_url=update_req.card_image_url,
                    card_image_file_id=update_req.card_image_file_id,
                    profile_bg_url=update_req.profile_bg_url,
                    profile_bg_file_id=update_req.profile_bg_file_id,
                    description=update_req.description,
                    enabled=update_req.enabled,
                    timezone=update_req.timezone,
                    timezone_source=update_req.timezone_source,
                    storage_limit=update_req.storage_limit,
                    notification_email_enabled=update_req.notification_email_enabled,
                    login_2fa_email_enabled=update_req.login_2fa_email_enabled,
                    request=request_compat(request, user_agent),
                )
                # Detached before blanking: the helpers below may commit.
                _scrub_password(user)

                # Get group memberships with admin status
                memberships = await txwtf.core._get_users_group_memberships(
                    session, user.id
                )

                # Get user emblems
                emblems_result = await session.exec(
                    select(UserEmblem).where(UserEmblem.user_id == user.id)
                )
                emblems = emblems_result.all()

                # Resolve avatar URL from file ID or legacy URL
                resolved_avatar_url = await resolve_user_avatar_url(session, user)

                # Resolve card, header image and profile background URLs
                resolved_card_image_url = await resolve_user_card_image_url(
                    session, user
                )
                resolved_header_image_url = await resolve_user_header_image_url(
                    session, user
                )
                resolved_profile_bg_url = await resolve_user_profile_bg_url(
                    session, user
                )

                return UserProfileResponse(
                    id=user.id,
                    username=user.username,
                    email=user.email,
                    name=user.name,
                    avatar_url=resolved_avatar_url,
                    avatar_file_id=user.avatar_file_id,
                    header_image_url=resolved_header_image_url,
                    header_image_file_id=user.header_image_file_id,
                    header_text=user.header_text,
                    card_image_url=resolved_card_image_url,
                    card_image_file_id=user.card_image_file_id,
                    profile_bg_url=resolved_profile_bg_url,
                    profile_bg_file_id=user.profile_bg_file_id,
                    email_verified=user.email_verified,
                    notification_email_enabled=user.notification_email_enabled,
                    login_2fa_email_enabled=user.login_2fa_email_enabled,
                    description=user.description,
                    enabled=user.enabled,
                    created_time=user.created_time,
                    last_login=user.last_login,
                    last_login_country=user.last_login_country,
                    timezone=user.timezone,
                    timezone_source=user.timezone_source,
                    view_count=user.view_count,
                    post_count=user.post_count,
                    status=user.status,
                    is_admin=user.is_admin,
                    is_guest=bool(user.is_guest),
                    storage_limit=user.storage_limit,
                    emblems=[
                        UserEmblemInfo(
                            emblem_type=e.emblem_type,
                            name=e.name,
                            icon=e.icon,
                            color=e.color,
                        )
                        for e in emblems
                    ],
                    groups=[
                        GroupMembershipInfo(
                            group_id=m["group_id"],
                            group_name=m["group_name"],
                            is_group_admin=m["is_group_admin"],
                        )
                        for m in memberships
                    ],
                )

    # ==================== User Status Endpoints ====================

    @router.get(
        "/status",
        response_model=UserStatusResponse,
    )
    async def get_my_status(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> UserStatusResponse:
        """
        Get the current user's status information.

        Returns the user's public status, manual status override, and last activity time.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload["user_id"]
                user: User = await txwtf.core.get_user(session, user_id)

                return UserStatusResponse(
                    user_id=user.id,
                    username=user.username,
                    status=user.status or "offline",
                    manual_status=user.manual_status,
                    last_activity=user.last_activity,
                    in_call=await in_call_for_viewer(session, user, user.id),
                )

    @router.put(
        "/status",
        response_model=UserStatusResponse,
    )
    async def set_my_status(
        request_data: UserStatusUpdateRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> UserStatusResponse:
        """
        Set the current user's manual status.

        Valid status values:
        - 'busy': Shows as Busy to others
        - 'dnd': Shows as Do Not Disturb to others
        - 'invisible': Appears Offline to others but still logged in
        - null: Clear manual status (return to automatic)
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload["user_id"]
                user: User = await txwtf.core.get_user(session, user_id)

                try:
                    new_status = await set_user_manual_status(
                        session,
                        user,
                        request_data.status,
                    )
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))

                await session.refresh(user)

                return UserStatusResponse(
                    user_id=user.id,
                    username=user.username,
                    status=user.status or "offline",
                    manual_status=user.manual_status,
                    last_activity=user.last_activity,
                )

    @router.get(
        "/{username}/status",
        response_model=UserStatusResponse,
    )
    async def get_user_status(
        username: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> UserStatusResponse:
        """
        Get another user's public status.

        Note: If the user has set their status to 'invisible', they will
        appear as 'offline' to others.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user: User = await txwtf.core.get_user(session, username=username)
                if not user:
                    raise HTTPException(status_code=404, detail="User not found")

                # Return public status (invisible users appear offline)
                public_status = get_public_user_status(user)

                return UserStatusResponse(
                    user_id=user.id,
                    username=user.username,
                    status=public_status,
                    manual_status=None,  # Don't expose others' manual status
                    last_activity=None,  # Don't expose others' last activity
                    # Only for a mutual follow, and only if the user lets
                    # mutuals see it (CALLS_AND_GUESTS.md section 3).
                    in_call=(
                        None
                        if public_status == "offline"
                        else await in_call_for_viewer(
                            session, user, token_payload["user_id"]
                        )
                    ),
                )

    @router.post(
        "/heartbeat",
        response_model=Dict[str, Any],
    )
    async def heartbeat(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> Dict[str, Any]:
        """
        Send a heartbeat to update user activity and keep status as online.

        This endpoint should be called periodically by the client when the user
        is actively interacting with the site (clicking, scrolling, viewing content).

        Returns:
            Dict with current status info
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload["user_id"]

                # Update activity timestamp
                await update_user_activity(session, user_id)

                # Get updated status
                user: User = await txwtf.core.get_user(session, user_id)

                return {
                    "status": user.status or "online",
                    "last_activity": (
                        user.last_activity.isoformat() if user.last_activity else None
                    ),
                }

    return router


def get_group_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["group"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/all",
        response_model=List[Group],
    )
    @copy_doc(txwtf.core.get_groups)
    async def get_groups(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[Group]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_groups(session)

    @router.get(
        "/",
        response_model=Union[Group, List[Group]],
    )
    @copy_doc(txwtf.core.get_group)
    async def get_group(
        group_id: Optional[int] = None,
        group_name: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Union[Group, List[Group]]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_group(
                    session,
                    group_id,
                    group_name,
                )

    @router.get(
        "/has",
        response_model=bool,
    )
    @copy_doc(txwtf.core.has_group)
    async def has_group(
        group_id: Optional[int] = None,
        group_name: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> bool:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.has_group(
                    session,
                    group_id,
                    group_name,
                )

    @router.post(
        "/",
        response_model=Group,
    )
    @copy_doc(txwtf.core.create_group)
    async def create_group(
        request: Request,
        cg_args: GroupCreate,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> Group:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.create_group(
                    session,
                    cg_args.group_name,
                    cg_args.description,
                    cg_args.permissions,
                    cg_args.add_creator_to_group,
                    request_compat(request, user_agent),
                )

    @router.delete(
        "/",
        response_model=None,
    )
    @copy_doc(txwtf.core.remove_group)
    async def remove_group(
        request: Request,
        group_name: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.remove_group(
                    session, group_name, request_compat(request, user_agent)
                )

    @router.get(
        "/contains",
        response_model=bool,
    )
    @copy_doc(txwtf.core.is_user_in_group)
    async def is_user_in_group(
        request: Request,
        group_id: int,
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> bool:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.is_user_in_group(
                    session,
                    group_id,
                    user_id,
                    # request_compat(request, user_agent)
                )

    @router.post(
        "/user",
        response_model=GroupAssociation,
    )
    @copy_doc(txwtf.core.add_user_to_group)
    async def add_user_to_group(
        request: Request,
        ga: GroupAssociationReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> GroupAssociation:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.add_user_to_group(
                    session,
                    ga.group_id,
                    ga.user_id,
                    request_compat(request, user_agent),
                    is_group_admin=ga.is_group_admin,
                )

    @router.put(
        "/user/admin",
        response_model=GroupAssociation,
    )
    async def set_user_group_admin(
        request: Request,
        req: SetGroupAdminReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> GroupAssociation:
        """
        Set whether a user is a group admin.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.set_user_group_admin(
                    session,
                    req.group_id,
                    req.user_id,
                    req.is_group_admin,
                    request_compat(request, user_agent),
                )

    @router.put(
        "/user/sysadmin",
        response_model=UserProfileResponse,
    )
    async def set_user_system_admin(
        request: Request,
        req: SetUserAdminReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> UserProfileResponse:
        """
        Set whether a user is a system administrator (super admin).
        Only existing super admins can grant or revoke admin status.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                user = await txwtf.core.set_user_admin(
                    session,
                    req.user_id,
                    req.is_admin,
                    request_compat(request, user_agent),
                )

                # Get avatar URL
                avatar_url = await resolve_user_avatar_url(session, user)

                return UserProfileResponse(
                    id=user.id,
                    username=user.username,
                    email=user.email,
                    name=user.name,
                    avatar_url=avatar_url,
                    avatar_file_id=user.avatar_file_id,
                    header_image_url=user.header_image_url,
                    header_image_file_id=user.header_image_file_id,
                    header_text=user.header_text,
                    card_image_url=user.card_image_url,
                    card_image_file_id=user.card_image_file_id,
                    email_verified=user.email_verified,
                    notification_email_enabled=user.notification_email_enabled,
                    login_2fa_email_enabled=user.login_2fa_email_enabled,
                    description=user.description,
                    enabled=user.enabled,
                    created_time=user.created_time,
                    last_login=user.last_login,
                    last_login_country=user.last_login_country,
                    timezone=user.timezone,
                    timezone_source=user.timezone_source,
                    view_count=user.view_count,
                    post_count=user.post_count,
                    status=user.status,
                    is_admin=user.is_admin,
                    is_guest=bool(user.is_guest),
                    storage_limit=user.storage_limit,
                )

    @router.put(
        "/user/password",
        response_model=ResponseSchema,
        summary="Set user password",
        description="Sets a user's password. Only super admins can use this endpoint.",
        tags=["admin", "users"],
    )
    async def set_user_password_admin(
        request: Request,
        req: SetUserPasswordReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> ResponseSchema:
        """
        Set a user's password. Only super admins can use this endpoint.
        Optionally force the user to change their password on next login.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await txwtf.core.set_user_password(
                    session,
                    req.user_id,
                    req.new_password,
                    req.force_change_on_login,
                    request_compat(request, user_agent),
                )

                return ResponseSchema(message="Password updated successfully")

    @router.put(
        "/user/password/self",
        response_model=ResponseSchema,
        summary="Change own password",
        description="Allows a logged-in user to change their own password.",
        tags=["users"],
    )
    async def change_own_password_endpoint(
        request: Request,
        req: ChangeOwnPasswordReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> ResponseSchema:
        """
        Change the current user's password.
        Requires providing the current password for verification.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await txwtf.core.change_own_password(
                    session,
                    req.current_password,
                    req.new_password,
                    request_compat(request, user_agent),
                )

                return ResponseSchema(message="Password changed successfully")

    @router.delete(
        "/user",
        response_model=None,
    )
    @copy_doc(txwtf.core.remove_user_from_group)
    async def remove_user_from_group(
        request: Request,
        ga: GroupAssociationReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.remove_user_from_group(
                    session,
                    ga.group_id,
                    ga.user_id,
                    request_compat(request, user_agent),
                )

    @router.get(
        "/user",
        response_model=List[int],
    )
    @copy_doc(txwtf.core.get_groups_users)
    async def get_groups_users(
        request: Request,
        group_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> List[int]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_groups_users(session, group_id)

    @router.get(
        "/members",
        response_model=List[dict],
    )
    @copy_doc(txwtf.core.get_groups_members)
    async def get_groups_members(
        request: Request,
        group_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> List[dict]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_groups_members(session, group_id)

    @router.get(
        "/desc",
        response_model=str,
    )
    @copy_doc(txwtf.core.get_group_description)
    async def get_group_description(
        group_name: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[int]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_group_description(
                    session,
                    group_name,
                )

    @router.put(
        "/desc",
        response_model=Group,
    )
    @copy_doc(txwtf.core.set_group_description)
    async def set_group_description(
        request: Request,
        group_desc_req: GroupDescSetReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> Group:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.set_group_description(
                    session,
                    group_desc_req.group_name,
                    group_desc_req.description,
                    request_compat(request, user_agent),
                )

    @router.get(
        "/perms",
        response_model=List[PermissionCode],
    )
    @copy_doc(txwtf.core.get_group_permissions)
    async def get_group_permissions(
        group_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[PermissionCode]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_group_permissions(session, group_id)

    return router


def get_permissions_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["perms"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/user",
        response_model=List[PermissionCode],
    )
    @copy_doc(txwtf.core.get_users_permissions)
    async def get_users_permissions(
        request: Request,
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> List[PermissionCode]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_users_permissions(session, user_id)

    @router.post(
        "/",
        response_model=List[GroupPermission],
    )
    @copy_doc(txwtf.core.add_group_permission)
    async def add_group_permission(
        request: Request,
        group_permissions: AddGroupPermissionReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> List[GroupPermission]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.add_group_permission(
                    session,
                    group_permissions.group_id,
                    group_permissions.permission_codes,
                    request_compat(request, user_agent),
                )

    @router.delete(
        "/",
        response_model=None,
    )
    @copy_doc(txwtf.core.remove_group_permission)
    async def remove_group_permission(
        request: Request,
        group_id: int,
        permission_codes: List[PermissionCode],
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.remove_group_permission(
                    session,
                    group_id,
                    permission_codes,
                    request_compat(request, user_agent),
                )

    @router.get(
        "/codes",
        response_model=Dict[str, int],
    )
    @copy_doc(txwtf.core.get_permission_codes)
    async def get_codes() -> Dict[str, int]:
        return txwtf.core.get_permission_codes()

    return router


def get_bank_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["bank"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.post(
        "/transfer",
        response_model=None,
    )
    @copy_doc(Bank.transfer)
    async def transfer(
        request: Request,
        transfer_req: BankAccountTransferReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                # TODO: handle both int and str args for convenience
                # from_id = await bank.get_name(transfer_req.from_account)
                # to_id = await bank.get_name(transfer_req.to_account)
                # TODO: track request request_compat(request, user_agent)
                await bank.transfer(
                    transfer_req.from_account_id,
                    transfer_req.to_account_id,
                    transfer_req.amount,
                    transfer_req.currency_symbol,
                )

    @router.get(
        "/balance",
        response_model=Decimal,
    )
    @copy_doc(Bank.balance)
    async def balance(
        account_id: int,
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Decimal:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.balance(account_id, currency_symbol)

    @router.get(
        "/accounts",
        response_model=List[int],
    )
    @copy_doc(Bank.accounts)
    async def accounts(
        pattern: Optional[str] = None,
        current_user_only: Optional[bool] = False,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Decimal:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.accounts(pattern, current_user_only)

    @router.get(
        "/currencies",
        response_model=List[str],
    )
    @copy_doc(Bank.currencies)
    async def currencies(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Decimal:
        # TODO: make a public version of this that doesn't require login
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.currencies()

    @router.get(
        "/accounts/count",
        response_model=int,
    )
    @copy_doc(Bank.num_accounts)
    async def num_accounts(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Decimal:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.num_accounts()

    @router.put(
        "/accounts/allow_negative",
        response_model=None,
    )
    @copy_doc(Bank.allow_negative)
    async def allow_negative(
        # request: Request,
        allow_neg_req: BankAccountsAllowNegativeReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                account_id = await bank.account(allow_neg_req.account_name)
                return await bank.allow_negative(
                    account_id,
                    allow_neg_req.currency_symbol,
                    allow_neg_req.allow,
                    allow_neg_req.limit,
                    # request_compat(request, user_agent)
                )

    @router.put(
        "/accounts/enable",
        response_model=None,
    )
    @copy_doc(Bank.enable)
    async def account_enable(
        # request: Request,
        account_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                await bank.enable(account_id)

    @router.put(
        "/accounts/disable",
        response_model=None,
    )
    @copy_doc(Bank.disable)
    async def account_disable(
        # request: Request,
        account_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                await bank.disable(account_id)

    @router.put(
        "/accounts/name",
        response_model=None,
    )
    @copy_doc(Bank.set_name)
    async def account_set_name(
        # request: Request,
        account_id: int,
        account_name: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                await bank.set_name(account_id, account_name)

    @router.get(
        "/accounts/name",
        response_model=str,
    )
    @copy_doc(Bank.get_name)
    async def account_get_name(
        # request: Request,
        account_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.get_name(account_id)

    @router.put(
        "/currencies/description",
        response_model=None,
    )
    @copy_doc(Bank.set_currency_description)
    async def set_currency_description(
        # request: Request,
        cur_desc: CurrencyDescReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                await bank.set_currency_description(
                    cur_desc.currency_symbol, cur_desc.currency_desc
                )

    @router.get(
        "/currencies/description",
        response_model=str,
    )
    @copy_doc(Bank.currency_description)
    async def get_currency_description(
        # request: Request,
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.currency_description(currency_symbol)

    @router.get(
        "/currencies/symbol",
        response_model=str,
    )
    @copy_doc(Bank.currency_symbol)
    async def get_currency_symbol(
        # request: Request,
        currency_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.currency_symbol(currency_id)

    @router.get(
        "/currencies/id",
        response_model=int,
    )
    @copy_doc(Bank.currency_id)
    async def get_currency_id(
        # request: Request,
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.currency_id(currency_symbol)

    @router.get(
        "/ledger",
        response_model=List[LedgerEntry],
    )
    @copy_doc(Bank.ledger)
    async def get_ledger(
        # request: Request,
        account_id: int,
        currency_symbol: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> List[LedgerEntry]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.ledger(account_id, currency_symbol)

    @router.get(
        "/ledger/paginated",
        response_model=dict,
    )
    async def get_ledger_paginated(
        account_id: int,
        currency_symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order_desc: bool = True,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        """
        Get paginated ledger entries for an account.

        Returns entries, total_count, limit, offset.
        """
        # Clamp client-supplied limit to a sane maximum to avoid unbounded queries.
        limit = min(limit, MAX_PAGE_LIMIT)
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.ledger_paginated(
                    account_id, currency_symbol, limit, offset, order_desc
                )

    @router.get(
        "/account",
        response_model=int,
    )
    @copy_doc(Bank.account)
    async def get_account_id(
        # request: Request,
        account_name: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        # user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.account(account_name)

    @router.get(
        "/currencies/details",
        response_model=List[dict],
    )
    @copy_doc(Bank.currencies_details)
    async def get_currencies_details(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[dict]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.currencies_details()

    @router.get(
        "/currency/details",
        response_model=dict,
    )
    @copy_doc(Bank.currency_details)
    async def get_currency_details(
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                return await bank.currency_details(currency_symbol)

    @router.put(
        "/currency/max_issuance",
        response_model=None,
    )
    @copy_doc(Bank.set_currency_max_issuance)
    async def set_currency_max_issuance(
        max_issuance_req: CurrencyMaxIssuanceReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                await bank.set_currency_max_issuance(
                    max_issuance_req.currency_symbol, max_issuance_req.max_issuance
                )

    @router.post(
        "/currency",
        response_model=dict,
    )
    @copy_doc(Bank.create_currency)
    async def create_currency(
        currency_req: CurrencyCreateReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                cur = await bank.create_currency(
                    currency_req.symbol,
                    currency_req.description,
                    currency_req.max_issuance,
                    currency_req.decimal_precision,
                )
                return {
                    "id": cur.id,
                    "symbol": cur.symbol,
                    "description": cur.description,
                    "decimal_precision": cur.decimal_precision,
                }

    @router.put(
        "/currency/decimal_precision",
        response_model=dict,
    )
    @copy_doc(Bank.set_currency_decimal_precision)
    async def set_currency_decimal_precision(
        req: CurrencyDecimalPrecisionReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                await bank.set_currency_decimal_precision(
                    req.currency_symbol, req.decimal_precision
                )
                return {"status": "ok"}

    return router


# Updated get_market_router function in __init__.py
def get_market_router(
    engine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["market"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    fee = MARKET_FEE

    @router.post(
        "/limit_order",
        response_model=LimitOrder,
    )
    @copy_doc(Market.add_limit_order)
    async def add_limit_order(
        order_req: MarketLimitOrderReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LimitOrder:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.add_limit_order(
                    order_req.account_id,
                    order_req.currency_symbol,
                    order_req.exchange_currency_symbol,
                    Decimal(order_req.amount),
                    Decimal(order_req.exchange_amount),
                )

    @router.post(
        "/limit_order/cancel",
        response_model=ResponseSchema,
    )
    @copy_doc(Market.cancel_limit_order)
    async def cancel_limit_order(
        order_id: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                await market.cancel_limit_order(order_id)
        return ResponseSchema(message="Order cancelled")

    @router.get(
        "/last_price",
        response_model=Optional[str],  # Return str for Decimal or None
    )
    @copy_doc(Market.last_price)
    async def get_last_price(
        symbol1: str,
        symbol2: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Optional[str]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                price = await market.last_price(symbol1, symbol2)
                return str(price) if price is not None else None

    @router.get(
        "/orders",
        response_model=List[LimitOrder],
    )
    @copy_doc(Market.list_orders)
    async def get_orders(
        account_id: int,
        currency_symbol: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[LimitOrder]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.list_orders(account_id, currency_symbol)

    @router.get(
        "/order_book",
        response_model=dict,
    )
    @copy_doc(Market.get_order_book)
    async def get_order_book(
        base_symbol: str,
        quote_symbol: str,
        limit: int = 50,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_order_book(base_symbol, quote_symbol, limit)

    @router.get(
        "/order_book/binned",
        response_model=dict,
    )
    @copy_doc(Market.get_order_book_binned)
    async def get_order_book_binned(
        base_symbol: str,
        quote_symbol: str,
        num_bins: int = 20,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_order_book_binned(
                    base_symbol, quote_symbol, num_bins
                )

    @router.get(
        "/trades",
        response_model=List[dict],
    )
    @copy_doc(Market.get_exchange_logs)
    async def get_exchange_logs(
        base_symbol: str,
        quote_symbol: str,
        limit: int = 100,
        offset: int = 0,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[dict]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_exchange_logs(
                    base_symbol, quote_symbol, limit, offset
                )

    @router.get(
        "/volume_24h",
        response_model=dict,
    )
    @copy_doc(Market.get_24h_volume)
    async def get_24h_volume(
        base_symbol: str,
        quote_symbol: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_24h_volume(base_symbol, quote_symbol)

    @router.get(
        "/trades/all",
        response_model=dict,
    )
    @copy_doc(Market.get_all_exchange_logs)
    async def get_all_exchange_logs(
        limit: int = 100,
        offset: int = 0,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_all_exchange_logs(limit, offset)

    @router.get(
        "/price_change",
        response_model=dict,
    )
    @copy_doc(Market.get_price_change)
    async def get_price_change(
        base_symbol: str,
        quote_symbol: str,
        hours: int = 24,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_price_change(base_symbol, quote_symbol, hours)

    @router.get(
        "/fee",
        response_model=str,
    )
    @copy_doc(Market.get_fee)
    async def get_fee_endpoint(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_fee()

    @router.get(
        "/candlesticks",
        response_model=dict,
    )
    @copy_doc(Market.get_candlesticks)
    async def get_candlesticks(
        base_symbol: str,
        quote_symbol: str,
        interval: str = "1h",
        limit: int = 100,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_candlesticks(
                    base_symbol, quote_symbol, interval, limit
                )

    @router.get(
        "/pairs",
        response_model=List[dict],
    )
    @copy_doc(Market.get_trading_pairs)
    async def get_trading_pairs(
        quote_symbol: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[dict]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.get_trading_pairs(quote_symbol=quote_symbol)

    @router.post(
        "/market_order",
        response_model=dict,
    )
    @copy_doc(Market.market_order)
    async def market_order(
        order_req: MarketMarketOrderReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> dict:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                market = Market(bank, fee)
                return await market.market_order(
                    order_req.account_id,
                    order_req.side,
                    order_req.base_symbol,
                    order_req.quote_symbol,
                    Decimal(order_req.amount),
                    (
                        Decimal(order_req.slippage_percent)
                        if order_req.slippage_percent
                        else Decimal("1.0")
                    ),
                )

    return router


def get_loan_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """
    Create the loan API router.

    Provides endpoints for peer-to-peer lending:
    - Loan offers: Create, list, cancel offers as a lender
    - Loan acceptance: Accept offers as a borrower
    - Loan payments: Make payments, track balance
    - Loan management: Forgive loans, check defaults
    """
    router = APIRouter(
        tags=["loan"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    # =========================================================================
    # Loan Offer Endpoints
    # =========================================================================

    @router.post(
        "/offer",
        response_model=LoanOfferResponse,
    )
    async def create_loan_offer(
        request: Request,
        offer_req: LoanOfferCreateReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanOfferResponse:
        """Create a new loan offer as a lender."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                offer = await loan_service.create_offer(
                    currency_symbol=offer_req.currency_symbol,
                    principal_amount=offer_req.principal_amount,
                    interest_rate=offer_req.interest_rate,
                    term_days=offer_req.term_days,
                    interest_type=InterestType(offer_req.interest_type),
                    compound_period_days=offer_req.compound_period_days,
                    min_collateral_amount=offer_req.min_collateral_amount,
                    collateral_currency_symbol=offer_req.collateral_currency_symbol,
                    description=offer_req.description,
                    expires_at=offer_req.expires_at,
                )

                currency_symbol = await bank.currency_symbol(offer.currency_id)
                collateral_symbol = await bank.currency_symbol(
                    offer.collateral_currency_id
                )
                lender = await get_user(session, user_id=offer.lender_user_id)

                return LoanOfferResponse(
                    id=offer.id,
                    lender_user_id=offer.lender_user_id,
                    lender_username=lender.username,
                    currency_symbol=currency_symbol,
                    principal_amount=str(offer.principal_amount),
                    interest_rate=str(offer.interest_rate),
                    term_days=offer.term_days,
                    interest_type=InterestType(offer.interest_type).name,
                    compound_period_days=offer.compound_period_days,
                    min_collateral_amount=str(offer.min_collateral_amount),
                    collateral_currency_symbol=collateral_symbol,
                    description=offer.description,
                    status=LoanOfferStatus(offer.status).name,
                    created_at=offer.created_at,
                    expires_at=offer.expires_at,
                )

    @router.delete(
        "/offer",
        response_model=LoanOfferResponse,
    )
    async def cancel_loan_offer(
        offer_req: LoanOfferCancelReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanOfferResponse:
        """Cancel a loan offer."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                offer = await loan_service.cancel_offer(offer_req.offer_id)

                currency_symbol = await bank.currency_symbol(offer.currency_id)
                collateral_symbol = await bank.currency_symbol(
                    offer.collateral_currency_id
                )
                lender = await get_user(session, user_id=offer.lender_user_id)

                return LoanOfferResponse(
                    id=offer.id,
                    lender_user_id=offer.lender_user_id,
                    lender_username=lender.username,
                    currency_symbol=currency_symbol,
                    principal_amount=str(offer.principal_amount),
                    interest_rate=str(offer.interest_rate),
                    term_days=offer.term_days,
                    interest_type=InterestType(offer.interest_type).name,
                    compound_period_days=offer.compound_period_days,
                    min_collateral_amount=str(offer.min_collateral_amount),
                    collateral_currency_symbol=collateral_symbol,
                    description=offer.description,
                    status=LoanOfferStatus(offer.status).name,
                    created_at=offer.created_at,
                    expires_at=offer.expires_at,
                )

    @router.get(
        "/offers",
        response_model=List[LoanOfferResponse],
    )
    async def list_loan_offers(
        currency_symbol: Optional[str] = None,
        lender_user_id: Optional[int] = None,
        status: Optional[int] = 1,  # Default to OPEN
        min_principal: Optional[Decimal] = None,
        max_principal: Optional[Decimal] = None,
        max_interest_rate: Optional[Decimal] = None,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[LoanOfferResponse]:
        """List available loan offers."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                offers = await loan_service.list_offers(
                    currency_symbol=currency_symbol,
                    lender_user_id=lender_user_id,
                    status=LoanOfferStatus(status) if status else None,
                    min_principal=min_principal,
                    max_principal=max_principal,
                    max_interest_rate=max_interest_rate,
                    limit=limit,
                    offset=offset,
                )

                # Cache usernames for performance
                user_cache = {}

                results = []
                for offer in offers:
                    cur_symbol = await bank.currency_symbol(offer.currency_id)
                    coll_symbol = await bank.currency_symbol(
                        offer.collateral_currency_id
                    )

                    # Get lender username
                    if offer.lender_user_id not in user_cache:
                        lender = await get_user(session, user_id=offer.lender_user_id)
                        user_cache[offer.lender_user_id] = lender.username
                    lender_username = user_cache[offer.lender_user_id]

                    results.append(
                        LoanOfferResponse(
                            id=offer.id,
                            lender_user_id=offer.lender_user_id,
                            lender_username=lender_username,
                            currency_symbol=cur_symbol,
                            principal_amount=str(offer.principal_amount),
                            interest_rate=str(offer.interest_rate),
                            term_days=offer.term_days,
                            interest_type=InterestType(offer.interest_type).name,
                            compound_period_days=offer.compound_period_days,
                            min_collateral_amount=str(offer.min_collateral_amount),
                            collateral_currency_symbol=coll_symbol,
                            description=offer.description,
                            status=LoanOfferStatus(offer.status).name,
                            created_at=offer.created_at,
                            expires_at=offer.expires_at,
                        )
                    )

                return results

    # =========================================================================
    # Loan Acceptance and Management
    # =========================================================================

    @router.post(
        "/accept",
        response_model=LoanResponse,
    )
    async def accept_loan_offer(
        accept_req: LoanAcceptOfferReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanResponse:
        """Accept a loan offer as a borrower."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                loan = await loan_service.accept_offer(
                    offer_id=accept_req.offer_id,
                    collateral_amount=accept_req.collateral_amount,
                )

                currency_symbol = await bank.currency_symbol(loan.currency_id)
                collateral_symbol = await bank.currency_symbol(
                    loan.collateral_currency_id
                )
                remaining = loan.total_due - loan.amount_paid

                return LoanResponse(
                    id=loan.id,
                    offer_id=loan.offer_id,
                    borrower_user_id=loan.borrower_user_id,
                    lender_user_id=loan.lender_user_id,
                    currency_symbol=currency_symbol,
                    principal_amount=str(loan.principal_amount),
                    interest_rate=str(loan.interest_rate),
                    term_days=loan.term_days,
                    interest_type=InterestType(loan.interest_type).name,
                    total_interest=str(loan.total_interest),
                    total_due=str(loan.total_due),
                    amount_paid=str(loan.amount_paid),
                    remaining=str(remaining),
                    collateral_currency_symbol=collateral_symbol,
                    collateral_amount=str(loan.collateral_amount),
                    status=LoanStatus(loan.status).name,
                    forgiven=loan.forgiven,
                    funded_at=loan.funded_at,
                    due_at=loan.due_at,
                    paid_off_at=loan.paid_off_at,
                    last_payment_at=loan.last_payment_at,
                )

    @router.get(
        "/",
        response_model=LoanResponse,
    )
    async def get_loan(
        loan_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanResponse:
        """Get a loan by ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                loan = await loan_service.get_loan(loan_id)

                currency_symbol = await bank.currency_symbol(loan.currency_id)
                collateral_symbol = await bank.currency_symbol(
                    loan.collateral_currency_id
                )
                remaining = loan.total_due - loan.amount_paid

                return LoanResponse(
                    id=loan.id,
                    offer_id=loan.offer_id,
                    borrower_user_id=loan.borrower_user_id,
                    lender_user_id=loan.lender_user_id,
                    currency_symbol=currency_symbol,
                    principal_amount=str(loan.principal_amount),
                    interest_rate=str(loan.interest_rate),
                    term_days=loan.term_days,
                    interest_type=InterestType(loan.interest_type).name,
                    total_interest=str(loan.total_interest),
                    total_due=str(loan.total_due),
                    amount_paid=str(loan.amount_paid),
                    remaining=str(remaining),
                    collateral_currency_symbol=collateral_symbol,
                    collateral_amount=str(loan.collateral_amount),
                    status=LoanStatus(loan.status).name,
                    forgiven=loan.forgiven,
                    funded_at=loan.funded_at,
                    due_at=loan.due_at,
                    paid_off_at=loan.paid_off_at,
                    last_payment_at=loan.last_payment_at,
                )

    @router.get(
        "/list",
        response_model=List[LoanResponse],
    )
    async def list_loans(
        borrower_user_id: Optional[int] = None,
        lender_user_id: Optional[int] = None,
        status: Optional[int] = None,
        currency_symbol: Optional[str] = None,
        current_user_only: bool = False,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[LoanResponse]:
        """List loans with optional filters."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                loans = await loan_service.list_loans(
                    borrower_user_id=borrower_user_id,
                    lender_user_id=lender_user_id,
                    status=LoanStatus(status) if status else None,
                    currency_symbol=currency_symbol,
                    current_user_only=current_user_only,
                    limit=limit,
                    offset=offset,
                )

                results = []
                for loan in loans:
                    cur_symbol = await bank.currency_symbol(loan.currency_id)
                    coll_symbol = await bank.currency_symbol(
                        loan.collateral_currency_id
                    )
                    remaining = loan.total_due - loan.amount_paid
                    results.append(
                        LoanResponse(
                            id=loan.id,
                            offer_id=loan.offer_id,
                            borrower_user_id=loan.borrower_user_id,
                            lender_user_id=loan.lender_user_id,
                            currency_symbol=cur_symbol,
                            principal_amount=str(loan.principal_amount),
                            interest_rate=str(loan.interest_rate),
                            term_days=loan.term_days,
                            interest_type=InterestType(loan.interest_type).name,
                            total_interest=str(loan.total_interest),
                            total_due=str(loan.total_due),
                            amount_paid=str(loan.amount_paid),
                            remaining=str(remaining),
                            collateral_currency_symbol=coll_symbol,
                            collateral_amount=str(loan.collateral_amount),
                            status=LoanStatus(loan.status).name,
                            forgiven=loan.forgiven,
                            funded_at=loan.funded_at,
                            due_at=loan.due_at,
                            paid_off_at=loan.paid_off_at,
                            last_payment_at=loan.last_payment_at,
                        )
                    )

                return results

    # =========================================================================
    # Loan Payments
    # =========================================================================

    @router.post(
        "/payment",
        response_model=LoanPaymentResponse,
    )
    async def make_loan_payment(
        payment_req: LoanPaymentReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanPaymentResponse:
        """Make a payment on a loan."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                payment = await loan_service.make_payment(
                    loan_id=payment_req.loan_id,
                    amount=payment_req.amount,
                )

                return LoanPaymentResponse(
                    id=payment.id,
                    loan_id=payment.loan_id,
                    amount=str(payment.amount),
                    principal_portion=str(payment.principal_portion),
                    interest_portion=str(payment.interest_portion),
                    paid_at=payment.paid_at,
                )

    @router.get(
        "/summary",
        response_model=LoanSummaryResponse,
    )
    async def get_loan_summary(
        loan_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanSummaryResponse:
        """Get detailed loan summary including payment history."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                summary = await loan_service.get_loan_summary(loan_id)

                return LoanSummaryResponse(
                    loan_id=summary["loan_id"],
                    status=summary["status"],
                    currency=summary["currency"],
                    principal=summary["principal"],
                    interest_rate=summary["interest_rate"],
                    interest_type=summary["interest_type"],
                    term_days=summary["term_days"],
                    total_interest=summary["total_interest"],
                    total_due=summary["total_due"],
                    amount_paid=summary["amount_paid"],
                    principal_paid=summary["principal_paid"],
                    interest_paid=summary["interest_paid"],
                    remaining=summary["remaining"],
                    collateral_currency=summary["collateral_currency"],
                    collateral_amount=summary["collateral_amount"],
                    funded_at=summary["funded_at"],
                    due_at=summary["due_at"],
                    paid_off_at=summary["paid_off_at"],
                    last_payment_at=summary["last_payment_at"],
                    payments=[
                        LoanPaymentResponse(
                            id=p["id"],
                            loan_id=loan_id,
                            amount=p["amount"],
                            principal_portion=p["principal"],
                            interest_portion=p["interest"],
                            paid_at=p["paid_at"],
                        )
                        for p in summary["payments"]
                    ],
                    borrower_user_id=summary["borrower_user_id"],
                    lender_user_id=summary["lender_user_id"],
                )

    # =========================================================================
    # Loan Forgiveness and Defaults
    # =========================================================================

    @router.post(
        "/forgive",
        response_model=LoanResponse,
    )
    async def forgive_loan(
        forgive_req: LoanForgiveReq,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> LoanResponse:
        """Forgive a loan (lender action)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                loan = await loan_service.forgive_loan(forgive_req.loan_id)

                currency_symbol = await bank.currency_symbol(loan.currency_id)
                collateral_symbol = await bank.currency_symbol(
                    loan.collateral_currency_id
                )
                remaining = loan.total_due - loan.amount_paid

                return LoanResponse(
                    id=loan.id,
                    offer_id=loan.offer_id,
                    borrower_user_id=loan.borrower_user_id,
                    lender_user_id=loan.lender_user_id,
                    currency_symbol=currency_symbol,
                    principal_amount=str(loan.principal_amount),
                    interest_rate=str(loan.interest_rate),
                    term_days=loan.term_days,
                    interest_type=InterestType(loan.interest_type).name,
                    total_interest=str(loan.total_interest),
                    total_due=str(loan.total_due),
                    amount_paid=str(loan.amount_paid),
                    remaining=str(remaining),
                    collateral_currency_symbol=collateral_symbol,
                    collateral_amount=str(loan.collateral_amount),
                    status=LoanStatus(loan.status).name,
                    forgiven=loan.forgiven,
                    funded_at=loan.funded_at,
                    due_at=loan.due_at,
                    paid_off_at=loan.paid_off_at,
                    last_payment_at=loan.last_payment_at,
                )

    @router.post(
        "/process_defaults",
        response_model=List[LoanResponse],
    )
    async def process_loan_defaults(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[LoanResponse]:
        """Process loan defaults (admin action)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                bank = Bank(session)
                loan_service = LoanService(bank)

                defaulted_loans = await loan_service.check_defaults()

                results = []
                for loan in defaulted_loans:
                    cur_symbol = await bank.currency_symbol(loan.currency_id)
                    coll_symbol = await bank.currency_symbol(
                        loan.collateral_currency_id
                    )
                    remaining = loan.total_due - loan.amount_paid
                    results.append(
                        LoanResponse(
                            id=loan.id,
                            offer_id=loan.offer_id,
                            borrower_user_id=loan.borrower_user_id,
                            lender_user_id=loan.lender_user_id,
                            currency_symbol=cur_symbol,
                            principal_amount=str(loan.principal_amount),
                            interest_rate=str(loan.interest_rate),
                            term_days=loan.term_days,
                            interest_type=InterestType(loan.interest_type).name,
                            total_interest=str(loan.total_interest),
                            total_due=str(loan.total_due),
                            amount_paid=str(loan.amount_paid),
                            remaining=str(remaining),
                            collateral_currency_symbol=coll_symbol,
                            collateral_amount=str(loan.collateral_amount),
                            status=LoanStatus(loan.status).name,
                            forgiven=loan.forgiven,
                            funded_at=loan.funded_at,
                            due_at=loan.due_at,
                            paid_off_at=loan.paid_off_at,
                            last_payment_at=loan.last_payment_at,
                        )
                    )

                return results

    return router


def get_auth_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["auth"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/sessions",
        response_model=List[AuthorizedSession],
    )
    @copy_doc(authorized_sessions)
    async def get_sessions(
        verified_only: bool = True,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[AuthorizedSession]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await authorized_sessions(
                    session, token_payload["user_id"], verified_only, jwt_secret
                )

    @router.post(
        "/deactivate",
        response_model=ResponseSchema,
    )
    @copy_doc(authorized_session_deactivate)
    async def deactivate_session(
        request: Request,
        session_uuid: str = Body(..., embed=True),
        user_agent: Annotated[Union[str, None], Header()] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await authorized_session_deactivate(
                    session, session_uuid, request_compat(request, user_agent)
                )

        return ResponseSchema(message="Session deactivated successfully")

    return router


def get_auth_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    router = APIRouter(
        tags=["auth"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/sessions",
        response_model=List[AuthorizedSession],
    )
    @copy_doc(authorized_sessions)
    async def get_sessions(
        verified_only: bool = True,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[AuthorizedSession]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await authorized_sessions(
                    session, token_payload["user_id"], verified_only, jwt_secret
                )

    @router.post(
        "/deactivate",
        response_model=ResponseSchema,
    )
    @copy_doc(authorized_session_deactivate)
    async def deactivate_session(
        request: Request,
        session_uuid: str = Body(..., embed=True),
        user_agent: Annotated[Union[str, None], Header()] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await authorized_session_deactivate(
                    session, session_uuid, request_compat(request, user_agent)
                )

        return ResponseSchema(message="Session deactivated successfully")

    return router


def get_site_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Router for site settings like logos."""
    router = APIRouter(
        tags=["site"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/logo",
        response_model=str,
    )
    @copy_doc(get_site_logo)
    async def get_logo() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_site_logo(session)

    @router.put(
        "/logo",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_site_logo)
    async def update_logo(
        url: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_site_logo(session, url)
        return UrlResponseSchema(url=url)

    @router.get(
        "/logo/small",
        response_model=str,
    )
    @copy_doc(get_site_logo_small)
    async def get_logo_small() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_site_logo_small(session)

    @router.put(
        "/logo/small",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_site_logo_small)
    async def update_logo_small(
        url: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_site_logo_small(session, url)
        return UrlResponseSchema(url=url)

    @router.get(
        "/logo/file",
        response_model=Optional[int],
        summary="Get site logo file ID",
        description="Get the file ID of the site logo attachment.",
    )
    async def get_logo_file() -> Optional[int]:
        """Get the site logo file ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_site_logo_file_id(session)

    @router.put(
        "/logo/file",
        response_model=ResponseSchema,
        summary="Set site logo file ID",
        description="Set the site logo as a user file attachment reference.",
    )
    async def update_logo_file(
        file_id: Optional[int] = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Set the site logo file ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_site_logo_file_id(session, file_id)
        return ResponseSchema(
            message="Site logo file updated" if file_id else "Site logo file cleared"
        )

    @router.get(
        "/logo/small/file",
        response_model=Optional[int],
        summary="Get small site logo file ID",
        description="Get the file ID of the small site logo attachment.",
    )
    async def get_logo_small_file() -> Optional[int]:
        """Get the small site logo file ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_site_logo_small_file_id(session)

    @router.put(
        "/logo/small/file",
        response_model=ResponseSchema,
        summary="Set small site logo file ID",
        description="Set the small site logo as a user file attachment reference.",
    )
    async def update_logo_small_file(
        file_id: Optional[int] = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Set the small site logo file ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_site_logo_small_file_id(session, file_id)
        return ResponseSchema(
            message=(
                "Small site logo file updated"
                if file_id
                else "Small site logo file cleared"
            )
        )

    @router.get(
        "/login-hero/file",
        response_model=Optional[int],
        summary="Get login hero file ID",
        description="Get the file ID of the login hero attachment.",
    )
    async def get_login_hero_file() -> Optional[int]:
        """Get the login hero file ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_login_hero_file_id(session)

    @router.put(
        "/login-hero/file",
        response_model=ResponseSchema,
        summary="Set login hero file ID",
        description="Set the login hero as a user file attachment reference.",
    )
    async def update_login_hero_file(
        # Default None (not ...) so an explicit {"file_id": null} clears the hero.
        # With Body(...) Pydantic v2 reports an explicit null as "Field required"
        # (422); the login hero is nullable and clearing it is a supported action.
        file_id: Optional[int] = Body(None, embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Set the login hero file ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_login_hero_file_id(session, file_id)
        return ResponseSchema(
            message="Login hero file updated" if file_id else "Login hero file cleared"
        )

    @router.get(
        "/login-hero/url",
        response_model=Optional[str],
        summary="Get login hero URL",
        description="Get the direct URL string of the login hero, if configured.",
    )
    async def get_login_hero_url_route() -> Optional[str]:
        """Get the login hero URL string."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_login_hero_url(session)

    @router.put(
        "/login-hero/url",
        response_model=ResponseSchema,
        summary="Set login hero URL",
        description=(
            "Set the login hero as a direct URL string. Takes precedence over "
            "the file reference and works where object storage exposes no public "
            'URL. Pass {"url": null} or an empty string to clear it.'
        ),
    )
    async def update_login_hero_url(
        # Default None so {"url": null} / omitted clears the hero URL (see the
        # file route above for why Body(None) rather than Body(...)).
        url: Optional[str] = Body(None, embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Set the login hero URL string."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_login_hero_url(session, url)
        return ResponseSchema(
            message="Login hero URL updated" if url else "Login hero URL cleared"
        )

    @router.get(
        "/title",
        response_model=str,
    )
    @copy_doc(get_site_title)
    async def get_title() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_site_title(session)

    @router.put(
        "/title",
        response_model=ResponseSchema,
    )
    @copy_doc(set_site_title)
    async def update_title(
        title: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_site_title(session, title)
        return ResponseSchema(message="Site title updated")

    @router.get(
        "/description",
        response_model=str,
    )
    @copy_doc(get_site_description)
    async def get_description() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_site_description(session)

    @router.put(
        "/description",
        response_model=ResponseSchema,
    )
    @copy_doc(set_site_description)
    async def update_description(
        description: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_site_description(session, description)
        return ResponseSchema(message="Site description updated")

    @router.get(
        "/admin_group",
        response_model=str,
    )
    @copy_doc(get_default_admin_group)
    async def get_admin_group() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_admin_group(session)

    @router.put(
        "/admin_group",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_admin_group)
    async def update_admin_group(
        group_name: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_admin_group(session, group_name)
        return UrlResponseSchema(url=group_name)

    @router.get(
        "/admin_group/description",
        response_model=str,
    )
    @copy_doc(get_default_admin_group_description)
    async def get_admin_group_desc() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_admin_group_description(session)

    @router.put(
        "/admin_group/description",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_admin_group_description)
    async def update_admin_group_desc(
        description: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_admin_group_description(session, description)
        return UrlResponseSchema(url=description)

    # Default Avatar endpoints
    @router.get(
        "/default_avatar",
        response_model=str,
    )
    @copy_doc(get_default_avatar)
    async def get_avatar() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_avatar(session)

    @router.put(
        "/default_avatar",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_avatar)
    async def update_avatar(
        url: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_avatar(session, url)
        return UrlResponseSchema(url=url)

    # Default Card Image endpoints
    @router.get(
        "/default_card_image",
        response_model=str,
    )
    @copy_doc(get_default_card_image)
    async def get_card_image() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_card_image(session)

    @router.put(
        "/default_card_image",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_card_image)
    async def update_card_image(
        url: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_card_image(session, url)
        return UrlResponseSchema(url=url)

    # Default Header Image endpoints
    @router.get(
        "/default_header_image",
        response_model=str,
    )
    @copy_doc(get_default_header_image)
    async def get_header_image() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_header_image(session)

    @router.put(
        "/default_header_image",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_header_image)
    async def update_header_image(
        url: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_header_image(session, url)
        return UrlResponseSchema(url=url)

    # Password Special Symbols endpoints
    @router.get(
        "/password/special_symbols",
        response_model=str,
    )
    @copy_doc(get_password_special_symbols)
    async def get_passwd_special_symbols() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_special_symbols(session)

    @router.put(
        "/password/special_symbols",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_password_special_symbols)
    async def update_passwd_special_symbols(
        symbols: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_special_symbols(session, symbols)
        return UrlResponseSchema(url=symbols)

    # Password Min Length endpoints
    @router.get(
        "/password/min_length",
        response_model=int,
    )
    @copy_doc(get_password_min_length)
    async def get_passwd_min_length() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_min_length(session)

    @router.put(
        "/password/min_length",
        response_model=int,
    )
    @copy_doc(set_password_min_length)
    async def update_passwd_min_length(
        length: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_min_length(session, length)
        return length

    # Password Max Length endpoints
    @router.get(
        "/password/max_length",
        response_model=int,
    )
    @copy_doc(get_password_max_length)
    async def get_passwd_max_length() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_max_length(session)

    @router.put(
        "/password/max_length",
        response_model=int,
    )
    @copy_doc(set_password_max_length)
    async def update_passwd_max_length(
        length: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_max_length(session, length)
        return length

    # Password Special Symbols Enabled endpoints
    @router.get(
        "/password/special_symbols_enabled",
        response_model=int,
    )
    @copy_doc(get_password_special_symbols_enabled)
    async def get_passwd_special_sym_enabled() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_special_symbols_enabled(session)

    @router.put(
        "/password/special_symbols_enabled",
        response_model=int,
    )
    @copy_doc(set_password_special_symbols_enabled)
    async def update_passwd_special_sym_enabled(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_special_symbols_enabled(session, enabled)
        return enabled

    # Password Min Length Enabled endpoints
    @router.get(
        "/password/min_length_enabled",
        response_model=int,
    )
    @copy_doc(get_password_min_length_enabled)
    async def get_passwd_min_len_enabled() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_min_length_enabled(session)

    @router.put(
        "/password/min_length_enabled",
        response_model=int,
    )
    @copy_doc(set_password_min_length_enabled)
    async def update_passwd_min_len_enabled(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_min_length_enabled(session, enabled)
        return enabled

    # Password Max Length Enabled endpoints
    @router.get(
        "/password/max_length_enabled",
        response_model=int,
    )
    @copy_doc(get_password_max_length_enabled)
    async def get_passwd_max_len_enabled() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_max_length_enabled(session)

    @router.put(
        "/password/max_length_enabled",
        response_model=int,
    )
    @copy_doc(set_password_max_length_enabled)
    async def update_passwd_max_len_enabled(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_max_length_enabled(session, enabled)
        return enabled

    # Password Digit Enabled endpoints
    @router.get(
        "/password/digit_enabled",
        response_model=int,
    )
    @copy_doc(get_password_digit_enabled)
    async def get_passwd_digit_enabled() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_digit_enabled(session)

    @router.put(
        "/password/digit_enabled",
        response_model=int,
    )
    @copy_doc(set_password_digit_enabled)
    async def update_passwd_digit_enabled(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_digit_enabled(session, enabled)
        return enabled

    # Password Upper Enabled endpoints
    @router.get(
        "/password/upper_enabled",
        response_model=int,
    )
    @copy_doc(get_password_upper_enabled)
    async def get_passwd_upper_enabled() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_upper_enabled(session)

    @router.put(
        "/password/upper_enabled",
        response_model=int,
    )
    @copy_doc(set_password_upper_enabled)
    async def update_passwd_upper_enabled(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_upper_enabled(session, enabled)
        return enabled

    # Password Lower Enabled endpoints
    @router.get(
        "/password/lower_enabled",
        response_model=int,
    )
    @copy_doc(get_password_lower_enabled)
    async def get_passwd_lower_enabled() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_password_lower_enabled(session)

    @router.put(
        "/password/lower_enabled",
        response_model=int,
    )
    @copy_doc(set_password_lower_enabled)
    async def update_passwd_lower_enabled(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_password_lower_enabled(session, enabled)
        return enabled

    # Default User Group endpoints
    @router.get(
        "/default_user_group",
        response_model=str,
    )
    @copy_doc(get_default_user_group)
    async def get_user_group() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_user_group(session)

    @router.put(
        "/default_user_group",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_user_group)
    async def update_user_group(
        group_name: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_user_group(session, group_name)
        return UrlResponseSchema(url=group_name)

    # Default User Group Description endpoints
    @router.get(
        "/default_user_group/description",
        response_model=str,
    )
    @copy_doc(get_default_user_group_description)
    async def get_user_group_desc() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_default_user_group_description(session)

    @router.put(
        "/default_user_group/description",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_default_user_group_description)
    async def update_user_group_desc(
        description: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_default_user_group_description(session, description)
        return UrlResponseSchema(url=description)

    # Email Validate Deliverability endpoints
    @router.get(
        "/email_validate_deliverability",
        response_model=int,
    )
    @copy_doc(get_email_validate_deliverability_enabled)
    async def get_email_validate_deliv() -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_email_validate_deliverability_enabled(session)

    @router.put(
        "/email_validate_deliverability",
        response_model=int,
    )
    @copy_doc(set_email_validate_deliverability_enabled)
    async def update_email_validate_deliv(
        enabled: int = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> int:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_email_validate_deliverability_enabled(session, enabled)
        return enabled

    # Generic Settings endpoints
    @router.get(
        "/setting",
        response_model=Optional[str],
    )
    @copy_doc(get_site_setting)
    async def get_generic_setting(
        key: str,
        default: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Optional[str]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Split key by dots to support nested settings
                keys = key.split(".")
                return await get_site_setting(session, *keys, default=default)

    @router.put(
        "/setting",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_site_setting)
    async def update_generic_setting(
        key: str = Body(...),
        value: str = Body(...),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Split key by dots to support nested settings
                keys = key.split(".")
                await set_site_setting(session, *keys, value)
        return UrlResponseSchema(url=value)

    # System Timezone endpoints
    @router.get(
        "/timezone",
        response_model=str,
    )
    @copy_doc(get_system_timezone)
    async def get_timezone() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_system_timezone(session)

    @router.put(
        "/timezone",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_system_timezone)
    async def update_timezone(
        timezone: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_system_timezone(session, timezone)
        return UrlResponseSchema(url=timezone)

    # ==================== Background Settings ====================

    @router.get(
        "/background",
        response_model=BackgroundSettingsResponse,
    )
    async def get_all_background_settings() -> BackgroundSettingsResponse:
        """Get all background settings.

        Returns the current background configuration: the mode, the
        attachment's ID, URL and fit, and the videos' IDs, fit and cycling.
        This endpoint is public (no auth required) so the background
        can be applied before user login.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                settings = await get_background_settings(session)

                # If there's an attachment ID, construct the URL. Content is
                # served at the API root (/social/files/...), NOT under /api/v1
                # (that prefix 404s on these deployments) — matches the backend's
                # own _content_url_for helper and the SPA's other file URLs.
                attachment_url = None
                if settings.get("attachment_id"):
                    attachment_url = (
                        f"/social/files/{settings['attachment_id']}/content"
                    )

                return BackgroundSettingsResponse(
                    mode=settings["mode"],
                    attachment_id=settings["attachment_id"],
                    attachment_fit=settings["attachment_fit"],
                    attachment_url=attachment_url,
                    video_ids=settings["video_ids"],
                    videos_fit=settings["videos_fit"],
                    videos_cycle=settings["videos_cycle"],
                )

    @router.get(
        "/background/mode",
        response_model=str,
    )
    @copy_doc(get_background_mode)
    async def get_bg_mode() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_background_mode(session)

    @router.put(
        "/background/mode",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_background_mode)
    async def update_bg_mode(
        mode: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_background_mode(session, mode)
        return UrlResponseSchema(url=mode)

    @router.get(
        "/background/attachment/id",
        response_model=Optional[int],
    )
    @copy_doc(get_background_attachment_id)
    async def get_bg_attachment_id() -> Optional[int]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_background_attachment_id(session)

    @router.put(
        "/background/attachment/id",
        response_model=ResponseSchema,
    )
    @copy_doc(set_background_attachment_id)
    async def update_bg_attachment_id(
        attachment_id: Optional[int] = Body(None, embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_background_attachment_id(session, attachment_id)
        return ResponseSchema(message="Attachment ID updated successfully")

    @router.get(
        "/background/attachment/fit",
        response_model=str,
    )
    @copy_doc(get_background_attachment_fit)
    async def get_bg_attachment_fit() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_background_attachment_fit(session)

    @router.put(
        "/background/attachment/fit",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_background_attachment_fit)
    async def update_bg_attachment_fit(
        fit: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_background_attachment_fit(session, fit)
        return UrlResponseSchema(url=fit)

    @router.get(
        "/background/videos/ids",
        response_model=List[int],
    )
    @copy_doc(get_background_videos_ids)
    async def get_bg_videos_ids() -> List[int]:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_background_videos_ids(session)

    @router.put(
        "/background/videos/ids",
        response_model=ResponseSchema,
    )
    @copy_doc(set_background_videos_ids)
    async def update_bg_videos_ids(
        ids: Optional[List[int]] = Body(None, embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_background_videos_ids(session, ids)
        return ResponseSchema(message="Video IDs updated successfully")

    @router.get(
        "/background/videos/fit",
        response_model=str,
    )
    @copy_doc(get_background_videos_fit)
    async def get_bg_videos_fit() -> str:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_background_videos_fit(session)

    @router.put(
        "/background/videos/fit",
        response_model=UrlResponseSchema,
    )
    @copy_doc(set_background_videos_fit)
    async def update_bg_videos_fit(
        fit: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UrlResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_background_videos_fit(session, fit)
        return UrlResponseSchema(url=fit)

    @router.get(
        "/background/videos/cycle",
        response_model=bool,
    )
    @copy_doc(get_background_videos_cycle)
    async def get_bg_videos_cycle() -> bool:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                return await get_background_videos_cycle(session)

    @router.put(
        "/background/videos/cycle",
        response_model=ResponseSchema,
    )
    @copy_doc(set_background_videos_cycle)
    async def update_bg_videos_cycle(
        cycle: bool = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await set_background_videos_cycle(session, cycle)
        return ResponseSchema(message="Video cycle setting updated successfully")

    # ==================== User Preferences ====================

    @router.get(
        "/preferences",
        response_model=Dict[str, str],
    )
    async def get_all_preferences(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, str]:
        """Get all preferences for the current user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_all_user_preferences(
                    session, token_payload["user_id"]
                )

    @router.get(
        "/preferences/{key}",
        response_model=Optional[str],
    )
    async def get_preference(
        key: str,
        default: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Optional[str]:
        """Get a specific preference for the current user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_user_preference(
                    session, token_payload["user_id"], key, default
                )

    @router.put(
        "/preferences/{key}",
        response_model=ResponseSchema,
    )
    async def update_preference(
        key: str,
        value: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Set a preference for the current user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await txwtf.core.set_user_preference(
                    session, token_payload["user_id"], key, value
                )
        return ResponseSchema(message=f"Preference '{key}' updated successfully")

    @router.delete(
        "/preferences/{key}",
        response_model=ResponseSchema,
    )
    async def delete_preference(
        key: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Delete a preference for the current user (revert to site default)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                deleted = await txwtf.core.delete_user_preference(
                    session, token_payload["user_id"], key
                )
                if deleted:
                    return ResponseSchema(
                        message=f"Preference '{key}' deleted successfully"
                    )
                return ResponseSchema(message=f"Preference '{key}' not found")

    @router.get(
        "/preferences/{key}/effective",
        response_model=Optional[str],
        summary="Get resolved preference value",
        description="""
        Returns the **resolved** (effective) value for a preference key by checking
        a cascading hierarchy of sources:
        
        1. **User Preference** (highest priority) - Value set by this specific user
        2. **Site-Wide Setting** - Global default configured by administrators
        3. **Request Default** - Fallback value provided in the API call
        
        This is useful for settings that can be customized per-user but have
        sensible site-wide defaults (e.g., theme, timezone, notification preferences).
        
        **Example Use Case:**
        - Site admin sets `theme` site setting to `"dark"`
        - User A sets their `theme` preference to `"light"` 
        - User B has no preference set
        
        When calling this endpoint for `theme`:
        - User A gets `"light"` (their personal preference)
        - User B gets `"dark"` (the site-wide default)
        
        Note: The key must be a valid identifier (letters, numbers, underscores,
        starting with a letter or underscore). Hyphens are not allowed.
        """,
    )
    async def get_effective_preference(
        key: str,
        default: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Optional[str]:
        """
        Get the resolved value of a preference by checking the cascading hierarchy:
        user preference -> site setting -> request default.

        This endpoint is also accessible as `/preferences/{key}/resolved` (alias).
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_effective_setting(
                    session, token_payload["user_id"], key, default
                )

    # Alias endpoint with clearer naming
    @router.get(
        "/preferences/{key}/resolved",
        response_model=Optional[str],
        summary="Get resolved preference value (alias)",
        description="Alias for `/preferences/{key}/effective`. See that endpoint for full documentation.",
        include_in_schema=True,
    )
    async def get_resolved_preference(
        key: str,
        default: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Optional[str]:
        """Alias for get_effective_preference with clearer naming."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await txwtf.core.get_effective_setting(
                    session, token_payload["user_id"], key, default
                )

    @router.get(
        "/storage/config",
        response_model=Dict[str, Any],
    )
    async def get_storage_info() -> Dict[str, Any]:
        """Get storage configuration info (max file size, allowed types, etc.)."""
        try:
            from txwtf.core.storage import get_storage_config

            config = get_storage_config()
            return {
                "max_file_size": config.max_file_size,
                "allowed_mime_types": config.allowed_mime_types,
                # The allow-list gates shared/global web-renderable media only.
                # A user/bot may store arbitrary blob types (application/json,
                # application/octet-stream, …) in their OWN private storage by
                # uploading with is_private=true.
                "arbitrary_types_allowed_for_private": True,
            }
        except RuntimeError:
            # Storage not initialized, return defaults
            return {
                "max_file_size": 50 * 1024 * 1024,
                "allowed_mime_types": [
                    "image/jpeg",
                    "image/png",
                    "image/gif",
                    "image/webp",
                    "video/mp4",
                    "video/webm",
                    "audio/mpeg",
                    "audio/ogg",
                    "audio/wav",
                    "application/pdf",
                    "text/plain",
                    "text/markdown",
                ],
                "arbitrary_types_allowed_for_private": True,
            }

    return router


def get_wallet_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Router exposing wallet deposit/withdrawal APIs."""

    router = APIRouter(
        tags=["wallet"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
        },
    )

    def _serialize_deposit(
        deposit: ExternalDeposit,
        address_map: Dict[int, str],
    ) -> DepositHistoryEntry:
        return DepositHistoryEntry(
            id=deposit.id,
            currency_symbol=deposit.currency_symbol,
            deposit_address_id=deposit.deposit_address_id,
            address=address_map.get(deposit.deposit_address_id),
            tx_hash=deposit.tx_hash,
            vout_index=deposit.vout_index,
            amount=deposit.amount,
            status=deposit.status.value if deposit.status else None,
            confirmations=deposit.confirmations,
            required_confirmations=deposit.required_confirmations,
            detected_at=deposit.detected_at,
            confirmed_at=deposit.confirmed_at,
            credited_at=deposit.credited_at,
        )

    def _serialize_withdrawal(withdrawal: ExternalWithdrawal) -> WithdrawalResponse:
        return WithdrawalResponse(
            id=withdrawal.id,
            user_id=withdrawal.user_id,
            account_id=withdrawal.account_id,
            currency_symbol=withdrawal.currency_symbol,
            to_address=withdrawal.to_address,
            amount=withdrawal.amount,
            network_fee=withdrawal.network_fee,
            total_deducted=withdrawal.total_deducted,
            status=withdrawal.status.value if withdrawal.status else None,
            auto_approved=withdrawal.auto_approved,
            requires_2fa=withdrawal.requires_2fa,
            twofa_verified=withdrawal.twofa_verified,
            tx_hash=withdrawal.tx_hash,
            confirmations=withdrawal.confirmations,
            created_at=withdrawal.created_at,
            approved_at=withdrawal.approved_at,
            broadcast_at=withdrawal.broadcast_at,
            confirmed_at=withdrawal.confirmed_at,
            cancelled_at=withdrawal.cancelled_at,
            error_message=withdrawal.error_message,
        )

    def _user_perms(
        target_user_id: int,
        actor_id: int,
        own_perm: PermissionCode,
        any_perm: PermissionCode,
    ) -> List[PermissionCode]:
        if target_user_id == actor_id:
            return [own_perm]
        return [any_perm]

    @router.get(
        "/deposit/address/{currency_symbol}",
        response_model=DepositAddressResponse,
    )
    async def get_deposit_address(
        currency_symbol: str,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> DepositAddressResponse:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletDepositAddressGet,
            PermissionCode.WalletDepositAddressGetAny,
        )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                address = await get_or_create_deposit_address(
                    session,
                    target_user_id,
                    currency_symbol.upper(),
                )
                return DepositAddressResponse(
                    currency_symbol=address.currency_symbol,
                    address=address.address,
                    created_at=address.created_at,
                    active=address.active,
                )

    @router.get(
        "/deposit/history",
        response_model=DepositHistoryResponse,
    )
    async def get_deposit_history(
        currency_symbol: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> DepositHistoryResponse:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletDepositHistoryGet,
            PermissionCode.WalletDepositHistoryGetAny,
        )
        filters = [ExternalDeposit.user_id == target_user_id]
        if currency_symbol:
            filters.append(ExternalDeposit.currency_symbol == currency_symbol.upper())
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                count_stmt = select(func.count(ExternalDeposit.id)).where(*filters)
                total = (await session.exec(count_stmt)).one()
                stmt = (
                    select(ExternalDeposit)
                    .where(*filters)
                    .order_by(ExternalDeposit.detected_at.desc())
                    .offset(offset)
                    .limit(limit)
                )
                deposits = (await session.exec(stmt)).all()
                address_ids = {d.deposit_address_id for d in deposits}
                address_map: Dict[int, str] = {}
                if address_ids:
                    addr_stmt = select(DepositAddress.id, DepositAddress.address).where(
                        DepositAddress.id.in_(address_ids)
                    )
                    addr_result = await session.exec(addr_stmt)
                    address_map = {addr_id: addr for addr_id, addr in addr_result.all()}
                return DepositHistoryResponse(
                    deposits=[_serialize_deposit(d, address_map) for d in deposits],
                    total=total or 0,
                )

    @router.get(
        "/deposit/{deposit_id}",
        response_model=DepositHistoryEntry,
    )
    async def get_deposit_detail(
        deposit_id: int,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> DepositHistoryEntry:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletDepositHistoryGet,
            PermissionCode.WalletDepositHistoryGetAny,
        )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                deposit = await session.get(ExternalDeposit, deposit_id)
                if not deposit or deposit.user_id != target_user_id:
                    raise HTTPException(status_code=404, detail="Deposit not found")
                address = await session.get(DepositAddress, deposit.deposit_address_id)
                address_map = {
                    deposit.deposit_address_id: address.address if address else None
                }
                return _serialize_deposit(deposit, address_map)

    @router.post(
        "/withdrawal",
        response_model=WithdrawalResponse,
    )
    async def submit_withdrawal(
        withdrawal_req: WithdrawalRequest,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalCreate],
            ) as session:
                account = await session.get(BankAccount, withdrawal_req.account_id)
                if not account or account.user_id != token_payload["user_id"]:
                    raise PermissionError("Cannot withdraw from this account")
                withdrawal = await create_withdrawal_request(
                    session,
                    token_payload["user_id"],
                    withdrawal_req.account_id,
                    withdrawal_req.currency_symbol.upper(),
                    withdrawal_req.to_address,
                    withdrawal_req.amount,
                    user_fee_rate=withdrawal_req.user_fee_rate,
                )
                await session.refresh(withdrawal)
                return _serialize_withdrawal(withdrawal)

    @router.post(
        "/withdrawal/{withdrawal_id}/cancel",
        response_model=WithdrawalResponse,
    )
    async def cancel_withdrawal_request(
        withdrawal_id: int,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalCancel],
            ) as session:
                withdrawal = await cancel_withdrawal(
                    session,
                    withdrawal_id,
                    token_payload["user_id"],
                )
                return _serialize_withdrawal(withdrawal)

    @router.post(
        "/withdrawal/{withdrawal_id}/verify-2fa",
        response_model=WithdrawalResponse,
    )
    async def verify_withdrawal_code(
        withdrawal_id: int,
        payload: Withdrawal2FARequest,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalCreate],
            ) as session:
                withdrawal = await verify_withdrawal_2fa(
                    session,
                    withdrawal_id,
                    token_payload["user_id"],
                    payload.code,
                )
                return _serialize_withdrawal(withdrawal)

    @router.get(
        "/withdrawal/history",
        response_model=WithdrawalHistoryResponse,
    )
    async def get_withdrawal_history(
        currency_symbol: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalHistoryResponse:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletWithdrawalHistoryGet,
            PermissionCode.WalletWithdrawalHistoryGetAny,
        )
        filters = [ExternalWithdrawal.user_id == target_user_id]
        if currency_symbol:
            filters.append(
                ExternalWithdrawal.currency_symbol == currency_symbol.upper()
            )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                count_stmt = select(func.count(ExternalWithdrawal.id)).where(*filters)
                total = (await session.exec(count_stmt)).one()
                stmt = (
                    select(ExternalWithdrawal)
                    .where(*filters)
                    .order_by(ExternalWithdrawal.created_at.desc())
                    .offset(offset)
                    .limit(limit)
                )
                withdrawals = (await session.exec(stmt)).all()
                return WithdrawalHistoryResponse(
                    withdrawals=[_serialize_withdrawal(w) for w in withdrawals],
                    total=total or 0,
                )

    @router.get(
        "/withdrawal/fee-estimate",
        response_model=FeeEstimateResponse,
    )
    async def estimate_fee(
        currency_symbol: str,
        user_fee_rate: Optional[str] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> FeeEstimateResponse:
        fee_override = None
        if user_fee_rate is not None:
            try:
                fee_override = Decimal(user_fee_rate)
            except (InvalidOperation, TypeError):
                raise ValueError("Invalid user_fee_rate")
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalCreate],
            ) as session:
                fee = await estimate_withdrawal_fee(
                    session,
                    currency_symbol.upper(),
                    fee_override,
                )
                return FeeEstimateResponse(
                    currency_symbol=currency_symbol.upper(),
                    fee=fee,
                )

    @router.get(
        "/withdrawal/{withdrawal_id}",
        response_model=WithdrawalResponse,
    )
    async def get_withdrawal_detail(
        withdrawal_id: int,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalResponse:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletWithdrawalHistoryGet,
            PermissionCode.WalletWithdrawalHistoryGetAny,
        )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                withdrawal = await session.get(ExternalWithdrawal, withdrawal_id)
                if not withdrawal or withdrawal.user_id != target_user_id:
                    raise HTTPException(status_code=404, detail="Withdrawal not found")
                return _serialize_withdrawal(withdrawal)

    @router.get(
        "/settings/{currency_symbol}",
        response_model=WalletSettingsResponse,
    )
    async def get_wallet_settings_endpoint(
        currency_symbol: str,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletSettingsResponse:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletSettingsGet,
            PermissionCode.WalletSettingsGetAny,
        )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                settings = await get_user_wallet_settings(
                    session,
                    target_user_id,
                    currency_symbol.upper(),
                )
                config = await get_wallet_config(
                    session,
                    currency_symbol.upper(),
                    require_enabled=False,
                )
                return WalletSettingsResponse(
                    user_id=settings.user_id,
                    currency_symbol=settings.currency_symbol,
                    auto_approve_threshold=settings.auto_approve_threshold,
                    require_2fa_for_withdrawals=settings.require_2fa_for_withdrawals,
                    email_on_deposit_detected=settings.email_on_deposit_detected,
                    email_on_deposit_confirmed=settings.email_on_deposit_confirmed,
                    email_on_withdrawal_approved=settings.email_on_withdrawal_approved,
                    email_on_withdrawal_confirmed=settings.email_on_withdrawal_confirmed,
                    default_withdrawal_address=settings.default_withdrawal_address,
                    system_auto_approve_threshold=config.system_auto_approve_threshold,
                )

    @router.put(
        "/settings/{currency_symbol}",
        response_model=WalletSettingsResponse,
    )
    async def update_wallet_settings_endpoint(
        currency_symbol: str,
        payload: WalletSettingsRequest,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletSettingsResponse:
        target_user_id = user_id or token_payload["user_id"]
        required_perms = _user_perms(
            target_user_id,
            token_payload["user_id"],
            PermissionCode.WalletSettingsSet,
            PermissionCode.WalletSettingsSetAny,
        )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                settings = await get_user_wallet_settings(
                    session,
                    target_user_id,
                    currency_symbol.upper(),
                )
                config = await get_wallet_config(
                    session,
                    currency_symbol.upper(),
                    require_enabled=False,
                )
                if payload.auto_approve_threshold is not None:
                    if payload.auto_approve_threshold < Decimal("0"):
                        raise ValueError("auto_approve_threshold must be non-negative")
                    if (
                        payload.auto_approve_threshold
                        > config.system_auto_approve_threshold
                    ):
                        raise ValueError("Threshold exceeds system limit")
                    settings.auto_approve_threshold = payload.auto_approve_threshold
                if payload.require_2fa_for_withdrawals is not None:
                    settings.require_2fa_for_withdrawals = (
                        payload.require_2fa_for_withdrawals
                    )
                if payload.email_on_deposit_detected is not None:
                    settings.email_on_deposit_detected = (
                        payload.email_on_deposit_detected
                    )
                if payload.email_on_deposit_confirmed is not None:
                    settings.email_on_deposit_confirmed = (
                        payload.email_on_deposit_confirmed
                    )
                if payload.email_on_withdrawal_approved is not None:
                    settings.email_on_withdrawal_approved = (
                        payload.email_on_withdrawal_approved
                    )
                if payload.email_on_withdrawal_confirmed is not None:
                    settings.email_on_withdrawal_confirmed = (
                        payload.email_on_withdrawal_confirmed
                    )
                if payload.default_withdrawal_address is not None:
                    cleaned = payload.default_withdrawal_address.strip()
                    settings.default_withdrawal_address = cleaned or None
                session.add(settings)
                await session.commit()
                await session.refresh(settings)
                return WalletSettingsResponse(
                    user_id=settings.user_id,
                    currency_symbol=settings.currency_symbol,
                    auto_approve_threshold=settings.auto_approve_threshold,
                    require_2fa_for_withdrawals=settings.require_2fa_for_withdrawals,
                    email_on_deposit_detected=settings.email_on_deposit_detected,
                    email_on_deposit_confirmed=settings.email_on_deposit_confirmed,
                    email_on_withdrawal_approved=settings.email_on_withdrawal_approved,
                    email_on_withdrawal_confirmed=settings.email_on_withdrawal_confirmed,
                    default_withdrawal_address=settings.default_withdrawal_address,
                    system_auto_approve_threshold=config.system_auto_approve_threshold,
                )

    # --------------------- Admin Endpoints ---------------------

    @router.get(
        "/admin/status/{currency_symbol}",
        response_model=WalletStatusResponse,
    )
    async def get_wallet_status_endpoint(
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletStatusResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminStatus],
            ) as session:
                status = await get_wallet_admin_status(session, currency_symbol.upper())
                return WalletStatusResponse(
                    currency_symbol=status.get(
                        "currency_symbol", currency_symbol.upper()
                    ),
                    enabled=status.get("enabled", False),
                    hot_wallet_loaded=status.get("hot_wallet_loaded", False),
                    wallet_name=status.get("wallet_name"),
                    balance=status.get("balance"),
                    txcount=status.get("txcount"),
                    warnings=status.get("warnings"),
                    error=status.get("error"),
                    capabilities=status.get("capabilities"),
                )

    @router.get(
        "/admin/reserve/{currency_symbol}",
        response_model=WalletReserveResponse,
    )
    async def get_wallet_reserve_endpoint(
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletReserveResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminStatus],
            ) as session:
                snapshot = await get_wallet_reserve_snapshot(
                    session, currency_symbol.upper()
                )
                return WalletReserveResponse(**snapshot)

    @router.post(
        "/admin/load/{currency_symbol}",
    )
    async def load_wallet_endpoint(
        currency_symbol: str,
        wallet_name: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminLoadUnload],
            ) as session:
                return await load_wallet_file(
                    session, currency_symbol.upper(), wallet_name
                )

    @router.post(
        "/admin/unload/{currency_symbol}",
    )
    async def unload_wallet_endpoint(
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminLoadUnload],
            ) as session:
                return await unload_wallet_file(session, currency_symbol.upper())

    @router.post(
        "/admin/backup/{currency_symbol}",
    )
    async def backup_wallet_endpoint(
        currency_symbol: str,
        destination_path: str = Body(..., embed=True, alias="destination"),
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminExportImport],
            ) as session:
                result = await backup_wallet(
                    session, currency_symbol.upper(), destination_path
                )
                return {"message": "Backup completed", **(result or {})}

    @router.post(
        "/admin/export/{currency_symbol}",
    )
    async def export_wallet_endpoint(
        currency_symbol: str,
        export_path: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminExportImport],
            ) as session:
                return await export_wallet_keys(
                    session, currency_symbol.upper(), export_path
                )

    @router.post(
        "/admin/import/{currency_symbol}",
    )
    async def import_wallet_endpoint(
        currency_symbol: str,
        import_path: str = Body(..., embed=True),
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ):
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminExportImport],
            ) as session:
                await import_wallet_keys(session, currency_symbol.upper(), import_path)
                return {"message": "Import completed"}

    @router.get(
        "/admin/config/{currency_symbol}",
        response_model=WalletConfigResponse,
    )
    async def get_wallet_config_endpoint(
        currency_symbol: str,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletConfigResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminConfig],
            ) as session:
                config = await get_wallet_config(
                    session,
                    currency_symbol.upper(),
                    require_enabled=False,
                )
                return WalletConfigResponse(
                    currency_symbol=config.currency_symbol,
                    rpc_host=config.rpc_host,
                    rpc_port=config.rpc_port,
                    rpc_user=config.rpc_user,
                    wallet_name=config.wallet_name,
                    required_confirmations=config.required_confirmations,
                    default_fee_rate=config.default_fee_rate,
                    min_fee_rate=config.min_fee_rate,
                    max_fee_rate=config.max_fee_rate,
                    min_deposit=config.min_deposit,
                    min_withdrawal=config.min_withdrawal,
                    max_withdrawal=config.max_withdrawal,
                    system_auto_approve_threshold=config.system_auto_approve_threshold,
                    verification_required_for_withdrawals=config.verification_required_for_withdrawals,
                    enabled=config.enabled,
                    hot_wallet_loaded=config.hot_wallet_loaded,
                )

    @router.get(
        "/admin/jobs/status",
        response_model=WalletJobStatusResponse,
    )
    async def get_wallet_job_status_endpoint(
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletJobStatusResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminStatus],
            ) as _session:
                manager = get_wallet_job_manager()
                if manager is None:
                    raise HTTPException(
                        status_code=503, detail="Wallet job manager not running"
                    )
                status = manager.status()
                return WalletJobStatusResponse(**status)

    @router.put(
        "/admin/config/{currency_symbol}",
        response_model=WalletConfigResponse,
    )
    async def update_wallet_config_endpoint(
        currency_symbol: str,
        payload: WalletConfigRequest,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WalletConfigResponse:
        updates = {
            key: value for key, value in payload.model_dump(exclude_none=True).items()
        }
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletAdminConfig],
            ) as session:
                config = await update_wallet_config_record(
                    session,
                    currency_symbol.upper(),
                    **updates,
                )
                return WalletConfigResponse(
                    currency_symbol=config.currency_symbol,
                    rpc_host=config.rpc_host,
                    rpc_port=config.rpc_port,
                    rpc_user=config.rpc_user,
                    wallet_name=config.wallet_name,
                    required_confirmations=config.required_confirmations,
                    default_fee_rate=config.default_fee_rate,
                    min_fee_rate=config.min_fee_rate,
                    max_fee_rate=config.max_fee_rate,
                    min_deposit=config.min_deposit,
                    min_withdrawal=config.min_withdrawal,
                    max_withdrawal=config.max_withdrawal,
                    system_auto_approve_threshold=config.system_auto_approve_threshold,
                    verification_required_for_withdrawals=config.verification_required_for_withdrawals,
                    enabled=config.enabled,
                    hot_wallet_loaded=config.hot_wallet_loaded,
                )

    @router.get(
        "/admin/pending-withdrawals",
        response_model=WithdrawalHistoryResponse,
    )
    async def list_pending_withdrawals(
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalHistoryResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalApprove],
            ) as session:
                filters = [
                    ExternalWithdrawal.status.in_(
                        [
                            WithdrawalStatus.PENDING_APPROVAL,
                            WithdrawalStatus.PENDING_2FA,
                        ]
                    )
                ]
                count_stmt = select(func.count(ExternalWithdrawal.id)).where(*filters)
                total = (await session.exec(count_stmt)).one()
                stmt = (
                    select(ExternalWithdrawal)
                    .where(*filters)
                    .order_by(ExternalWithdrawal.created_at.asc())
                    .offset(offset)
                    .limit(limit)
                )
                withdrawals = (await session.exec(stmt)).all()
                return WithdrawalHistoryResponse(
                    withdrawals=[_serialize_withdrawal(w) for w in withdrawals],
                    total=total or 0,
                )

    @router.post(
        "/admin/approve/{withdrawal_id}",
        response_model=WithdrawalResponse,
    )
    async def approve_withdrawal_endpoint(
        withdrawal_id: int,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalApprove],
            ) as session:
                withdrawal = await approve_withdrawal(
                    session,
                    withdrawal_id,
                    token_payload["user_id"],
                )
                return _serialize_withdrawal(withdrawal)

    @router.post(
        "/admin/reject/{withdrawal_id}",
        response_model=WithdrawalResponse,
    )
    async def reject_withdrawal_endpoint(
        withdrawal_id: int,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ) -> WithdrawalResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.WalletWithdrawalReject],
            ) as session:
                withdrawal = await reject_withdrawal(
                    session,
                    withdrawal_id,
                    token_payload["user_id"],
                )
                return _serialize_withdrawal(withdrawal)

    return router


def get_email_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Router for email settings, verification, and notification email job."""
    router = APIRouter(
        tags=["email"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/settings",
        response_model=EmailSettingsResponse,
    )
    async def get_email_settings(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> EmailSettingsResponse:
        """Get email server settings (SMTP/IMAP)."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.EmailSettingsGet],
            ) as session:
                from txwtf.core.email import get_email_config_from_settings

                config = await get_email_config_from_settings(session)
                return EmailSettingsResponse(**config.to_dict())

    @router.put(
        "/settings",
        response_model=EmailSettingsResponse,
    )
    async def update_email_settings(
        request: Request,
        settings: EmailSettingsUpdateRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> EmailSettingsResponse:
        """Update email server settings (SMTP/IMAP)."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.EmailSettingsSet],
            ) as session:
                from txwtf.core.email import (
                    get_email_config_from_settings,
                    save_email_config_to_settings,
                    EmailConfig,
                )

                current = await get_email_config_from_settings(session)
                # Update only provided fields
                if settings.email_enabled is not None:
                    current.email_enabled = settings.email_enabled
                if settings.smtp_host is not None:
                    current.smtp_host = settings.smtp_host
                if settings.smtp_port is not None:
                    current.smtp_port = settings.smtp_port
                if settings.smtp_username is not None:
                    current.smtp_username = settings.smtp_username
                if settings.smtp_password is not None:
                    current.smtp_password = settings.smtp_password
                if settings.smtp_use_tls is not None:
                    current.smtp_use_tls = settings.smtp_use_tls
                if settings.smtp_use_ssl is not None:
                    current.smtp_use_ssl = settings.smtp_use_ssl
                if settings.smtp_from_address is not None:
                    current.smtp_from_address = settings.smtp_from_address
                if settings.smtp_from_name is not None:
                    current.smtp_from_name = settings.smtp_from_name
                if settings.imap_host is not None:
                    current.imap_host = settings.imap_host
                if settings.imap_port is not None:
                    current.imap_port = settings.imap_port
                if settings.imap_username is not None:
                    current.imap_username = settings.imap_username
                if settings.imap_password is not None:
                    current.imap_password = settings.imap_password
                if settings.imap_use_ssl is not None:
                    current.imap_use_ssl = settings.imap_use_ssl
                await save_email_config_to_settings(session, current)
                return EmailSettingsResponse(**current.to_dict())

    @router.post(
        "/test/smtp",
        response_model=EmailTestResponse,
    )
    async def test_smtp(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> EmailTestResponse:
        """Test SMTP connection."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.EmailTestConnection],
            ) as session:
                from txwtf.core.email import (
                    get_email_config_from_settings,
                    check_smtp_connection,
                )

                config = await get_email_config_from_settings(session)
                result = await check_smtp_connection(config)
                return EmailTestResponse(**result)

    @router.post(
        "/test/imap",
        response_model=EmailTestResponse,
    )
    async def test_imap(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> EmailTestResponse:
        """Test IMAP connection."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.EmailTestConnection],
            ) as session:
                from txwtf.core.email import (
                    get_email_config_from_settings,
                    check_imap_connection,
                )

                config = await get_email_config_from_settings(session)
                result = await check_imap_connection(config)
                return EmailTestResponse(**result)

    @router.post(
        "/test/send",
        response_model=EmailTestResponse,
    )
    async def send_test_email_endpoint(
        request: Request,
        body: EmailTestSendRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> EmailTestResponse:
        """Send a test email to verify end-to-end SMTP delivery."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.EmailTestConnection],
            ) as session:
                from txwtf.core.email import (
                    get_email_config_from_settings,
                    send_email,
                )

                to_address = (body.to_address or "").strip()
                if not to_address:
                    return EmailTestResponse(
                        success=False,
                        message="A recipient address is required.",
                    )

                config = await get_email_config_from_settings(session)
                if not config.smtp_configured:
                    return EmailTestResponse(
                        success=False,
                        message="SMTP is not configured.",
                    )

                subject = "tx.wtf test email"
                body_text = (
                    "This is a test email from tx.wtf confirming that your "
                    f"SMTP settings are working. It was sent to {to_address}."
                )
                sent = await send_email(config, to_address, subject, body_text)
                if sent:
                    return EmailTestResponse(
                        success=True,
                        message=f"Test email sent to {to_address}.",
                    )
                return EmailTestResponse(
                    success=False,
                    message=f"Failed to send test email to {to_address}.",
                )

    @router.post(
        "/verify/send",
        response_model=EmailVerificationSendResponse,
        responses={
            502: {"description": "The verification email could not be sent"},
            503: {
                "description": "Email is not configured or not enabled on this server"
            },
        },
    )
    async def send_verification_email(
        request: Request,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> EmailVerificationSendResponse:
        """Send email verification code. If user_id not specified, uses current user.

        The code is generated and stored even when it cannot be emailed, but
        the response is only 200 when the email actually went out:

        - 503 when email is not configured, or not enabled, on this server
        - 502 when the SMTP send was attempted and failed
        """
        async with map_txwtf_errors(
            code_map={
                ErrorCode.EmailNotEnabled: 503,
                ErrorCode.EmailSendFailed: 502,
            }
        ):
            target_user_id = user_id or token_payload["user_id"]
            if target_user_id != token_payload["user_id"]:
                required_perms = [PermissionCode.EmailVerificationSend]
            else:
                required_perms = [PermissionCode.EmailVerificationSendSelf]
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                # require_delivery=True: raise (after the code is stored and
                # logged) instead of claiming success when nothing was sent.
                await txwtf.core.generate_email_verification_code(
                    session,
                    target_user_id,
                    request_compat(request, user_agent),
                    require_delivery=True,
                )
                return EmailVerificationSendResponse(
                    success=True,
                    message="Verification email sent. Check your inbox for the code.",
                )

    @router.post(
        "/verify",
        response_model=EmailVerificationResponse,
    )
    async def verify_email(
        request: Request,
        verify_req: EmailVerificationRequest,
        user_id: Optional[int] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> EmailVerificationResponse:
        """Verify email with code. If user_id not specified, uses current user."""
        async with map_txwtf_errors():
            target_user_id = user_id or token_payload["user_id"]
            if target_user_id != token_payload["user_id"]:
                required_perms = [PermissionCode.EmailVerificationVerify]
            else:
                required_perms = [PermissionCode.EmailVerificationVerifySelf]
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                await txwtf.core.verify_email_code(
                    session,
                    target_user_id,
                    verify_req.code,
                    request_compat(request, user_agent),
                )
                return EmailVerificationResponse(
                    success=True, message="Email verified successfully!"
                )

    @router.get(
        "/notification-job/status",
        response_model=NotificationEmailJobStatusResponse,
    )
    async def get_notification_email_job_status(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> NotificationEmailJobStatusResponse:
        """Get notification email job status."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.NotificationEmailJobView],
            ) as session:
                from txwtf.core.notification_email import (
                    get_notification_email_job_manager,
                )

                manager = get_notification_email_job_manager()
                if manager is None:
                    return NotificationEmailJobStatusResponse(
                        running=False,
                        enabled=False,
                        interval_minutes=5,
                    )
                status = manager.status()
                return NotificationEmailJobStatusResponse(**status)

    @router.put(
        "/notification-job/config",
        response_model=NotificationEmailJobStatusResponse,
    )
    async def configure_notification_email_job(
        request: Request,
        config: NotificationEmailJobConfigRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> NotificationEmailJobStatusResponse:
        """Configure the notification email job (enable/disable, interval)."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.NotificationEmailJobManage],
            ) as session:
                from txwtf.core.notification_email import (
                    get_notification_email_job_manager,
                )

                manager = get_notification_email_job_manager()
                if manager is None:
                    raise ValueError("Notification email job manager is not running")
                if config.enabled is not None:
                    manager.set_enabled(config.enabled)
                if config.interval_minutes is not None:
                    manager.set_interval(config.interval_minutes)
                status = manager.status()
                return NotificationEmailJobStatusResponse(**status)

    @router.post(
        "/notification-job/run",
        response_model=NotificationEmailJobStatusResponse,
    )
    async def force_run_notification_email_job(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> NotificationEmailJobStatusResponse:
        """Force run the notification email job immediately."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.NotificationEmailJobManage],
            ) as session:
                from txwtf.core.notification_email import (
                    get_notification_email_job_manager,
                )

                manager = get_notification_email_job_manager()
                if manager is None:
                    raise ValueError("Notification email job manager is not running")
                await manager.run_once()
                status = manager.status()
                return NotificationEmailJobStatusResponse(**status)

    return router


def get_logs_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Router for system log access."""
    router = APIRouter(
        tags=["logs"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/",
        response_model=SystemLogResponse,
    )
    @copy_doc(txwtf.core.get_system_log)
    async def get_system_log(
        request: Request,
        user_id: Optional[int] = None,
        event_code: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        order_desc: bool = True,
        start_time: Annotated[
            Optional[datetime],
            Query(
                alias="from",
                description="Only entries at or after this time (ISO 8601).",
            ),
        ] = None,
        end_time: Annotated[
            Optional[datetime],
            Query(
                alias="to",
                description="Only entries before this time (ISO 8601).",
            ),
        ] = None,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_agent: Annotated[Union[str, None], Header()] = None,
    ) -> SystemLogResponse:
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                entries, total_count = await txwtf.core.get_system_log(
                    session,
                    user_id=user_id,
                    event_code=event_code,
                    limit=limit,
                    offset=offset,
                    order_desc=order_desc,
                    start_time=start_time,
                    end_time=end_time,
                )
                # Resolve usernames for all entries
                user_ids = set(e.user_id for e in entries if e.user_id is not None)
                username_map = {}
                if user_ids:
                    from txwtf.core.model import User
                    from sqlmodel import select

                    stmt = select(User.id, User.username).where(
                        User.id.in_(list(user_ids))
                    )
                    result = await session.exec(stmt)
                    for uid, uname in result.all():
                        username_map[uid] = uname
                return SystemLogResponse(
                    entries=[
                        SystemLogEntry(
                            id=e.id,
                            user_id=e.user_id,
                            username=username_map.get(e.user_id) if e.user_id else None,
                            auth_user_id=e.auth_user_id,
                            event_code=e.event_code,
                            event_time=e.event_time,
                            event_desc=e.event_desc,
                            referrer=e.referrer,
                            user_agent=e.user_agent,
                            remote_addr=e.remote_addr,
                            endpoint=e.endpoint,
                        )
                        for e in entries
                    ],
                    total_count=total_count,
                    limit=limit,
                    offset=offset,
                )

    return router


def get_stats_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Router for statistics access."""
    router = APIRouter(
        tags=["stats"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/exchange",
        response_model=ExchangeStatsResponse,
    )
    async def get_exchange_statistics(
        request: Request,
        hours: int = 24,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ExchangeStatsResponse:
        """Get exchange/trading statistics for the specified time period."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsExchangeView],
            ) as session:
                stats = await get_exchange_stats(session, hours=hours)
                return ExchangeStatsResponse(**stats)

    @router.get(
        "/transfer",
        response_model=TransferStatsResponse,
    )
    async def get_transfer_statistics(
        request: Request,
        hours: int = 24,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TransferStatsResponse:
        """Get transfer statistics for the specified time period."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsTransferView],
            ) as session:
                stats = await get_transfer_stats(session, hours=hours)
                return TransferStatsResponse(**stats)

    @router.get(
        "/api",
        response_model=ApiStatsResponse,
    )
    async def get_api_statistics(
        request: Request,
        hours: int = 24,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ApiStatsResponse:
        """Get API request statistics for the specified time period."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsApiView],
            ) as session:
                stats = await get_api_stats(session, hours=hours)
                return ApiStatsResponse(**stats)

    @router.get(
        "/user",
        response_model=UserStatsResponse,
    )
    async def get_user_statistics(
        request: Request,
        hours: int = 24,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UserStatsResponse:
        """Get user activity statistics for the specified time period."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsUserView],
            ) as session:
                stats = await get_user_stats(session, hours=hours)
                return UserStatsResponse(**stats)

    @router.get(
        "/user/{user_id}",
        response_model=UserDetailStatsResponse,
    )
    async def get_user_detail_statistics(
        request: Request,
        user_id: int,
        hours: int = 24,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> UserDetailStatsResponse:
        """Get detailed statistics for a specific user."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsUserView],
            ) as session:
                stats = await get_user_detail_stats(
                    session, user_id=user_id, hours=hours
                )
                return UserDetailStatsResponse(**stats)

    @router.get(
        "/job/status",
        response_model=StatsJobStatusResponse,
    )
    async def get_stats_job_status(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StatsJobStatusResponse:
        """Get the current status of the statistics background job."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsJobView],
            ) as session:
                manager = get_stats_job_manager()
                status = manager.status()
                return StatsJobStatusResponse(**status)

    @router.put(
        "/job/config",
        response_model=StatsJobStatusResponse,
    )
    async def configure_stats_job(
        request: Request,
        config: StatsJobConfigRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StatsJobStatusResponse:
        """Configure the statistics background job."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsJobManage],
            ) as session:
                manager = get_stats_job_manager()
                if config.enabled is not None:
                    manager.set_enabled(config.enabled)
                if config.interval_seconds is not None:
                    manager.set_interval(config.interval_seconds)
                if config.hours_list is not None:
                    manager.set_hours_list(config.hours_list)
                status = manager.status()
                return StatsJobStatusResponse(**status)

    @router.post(
        "/job/run",
        response_model=StatsJobStatusResponse,
    )
    async def run_stats_job(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StatsJobStatusResponse:
        """Manually trigger the statistics job to run immediately."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsJobManage],
            ) as session:
                manager = get_stats_job_manager()
                await manager.run_now()
                status = manager.status()
                return StatsJobStatusResponse(**status)

    return router


def get_retention_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Router for data retention policy management."""
    router = APIRouter(
        tags=["retention"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    @router.get(
        "/settings",
        response_model=RetentionSettingsResponse,
    )
    async def get_retention_settings(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RetentionSettingsResponse:
        """Get all data retention policy settings."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionGet],
            ) as session:
                settings = await get_all_retention_settings(session)
                return RetentionSettingsResponse(
                    settings={
                        k: RetentionSettingResponse(data_type=k, **v)
                        for k, v in settings.items()
                    }
                )

    @router.get(
        "/settings/{data_type}",
        response_model=RetentionSettingResponse,
    )
    async def get_retention_setting_for_type(
        request: Request,
        data_type: str,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RetentionSettingResponse:
        """Get retention policy setting for a specific data type."""
        async with map_txwtf_errors():
            if data_type not in RETENTION_DATA_TYPES:
                raise ValueError(f"Invalid data type: {data_type}")
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionGet],
            ) as session:
                days = await get_retention_setting(session, data_type)
                enabled = await get_retention_enabled(session, data_type)
                return RetentionSettingResponse(
                    data_type=data_type, days=days, enabled=enabled
                )

    @router.put(
        "/settings/{data_type}",
        response_model=RetentionSettingResponse,
    )
    async def set_retention_setting_for_type(
        request: Request,
        data_type: str,
        req: RetentionSettingSetRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RetentionSettingResponse:
        """Set retention policy for a specific data type."""
        async with map_txwtf_errors():
            if data_type not in RETENTION_DATA_TYPES:
                raise ValueError(f"Invalid data type: {data_type}")
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionSet],
            ) as session:
                if req.days is not None:
                    await set_retention_setting(session, data_type, req.days)
                if req.enabled is not None:
                    await set_retention_enabled(session, data_type, req.enabled)

                days = await get_retention_setting(session, data_type)
                enabled = await get_retention_enabled(session, data_type)
                return RetentionSettingResponse(
                    data_type=data_type, days=days, enabled=enabled
                )

    @router.get(
        "/stats",
        response_model=RetentionStatsResponse,
    )
    async def get_data_retention_stats(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RetentionStatsResponse:
        """Get statistics about data that would be affected by retention policies."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionGet],
            ) as session:
                stats = await get_retention_stats(session)
                return RetentionStatsResponse(
                    stats={k: RetentionStatsDataType(**v) for k, v in stats.items()}
                )

    @router.post(
        "/purge/{data_type}",
        response_model=PurgeResultDataType,
    )
    async def purge_data_type(
        request: Request,
        data_type: str,
        dry_run: bool = False,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PurgeResultDataType:
        """Purge old data for a specific data type based on retention policy."""
        async with map_txwtf_errors():
            if data_type not in RETENTION_DATA_TYPES:
                raise ValueError(f"Invalid data type: {data_type}")
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionPurge],
            ) as session:
                result = await purge_old_data(session, data_type, dry_run=dry_run)
                return PurgeResultDataType(**result)

    @router.post(
        "/purge",
        response_model=PurgeAllResponse,
    )
    async def purge_all_data_types(
        request: Request,
        dry_run: bool = False,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PurgeAllResponse:
        """Purge old data for all data types based on their retention policies."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionPurge],
            ) as session:
                results = await purge_all_old_data(session, dry_run=dry_run)
                return PurgeAllResponse(
                    dry_run=dry_run,
                    results={k: PurgeResultDataType(**v) for k, v in results.items()},
                )

    @router.get(
        "/export/{data_type}",
    )
    async def export_data_type(
        request: Request,
        data_type: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        format: str = "json",
        limit: int = 10000,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ):
        """Export data for archival or analysis."""
        from fastapi.responses import Response
        from datetime import datetime as dt

        # Clamp client-supplied limit so an export cannot request an unbounded dump.
        limit = min(limit, MAX_EXPORT_LIMIT)
        async with map_txwtf_errors():
            if data_type not in RETENTION_DATA_TYPES:
                raise ValueError(f"Invalid data type: {data_type}")

            # Parse dates
            parsed_start = None
            parsed_end = None
            if start_date:
                parsed_start = dt.fromisoformat(start_date.replace("Z", "+00:00"))
            if end_date:
                parsed_end = dt.fromisoformat(end_date.replace("Z", "+00:00"))

            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionExport],
            ) as session:
                content, content_type = await export_data(
                    session,
                    data_type,
                    start_date=parsed_start,
                    end_date=parsed_end,
                    format=format,
                    limit=limit,
                )

                # Set filename for download
                timestamp = dt.now().strftime("%Y%m%d_%H%M%S")
                filename = f"{data_type}_{timestamp}.{format}"

                return Response(
                    content=content,
                    media_type=content_type,
                    headers={
                        "Content-Disposition": f'attachment; filename="{filename}"'
                    },
                )

    @router.get(
        "/types",
    )
    async def get_data_types(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[str]:
        """Get list of data types that can have retention policies."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.DataRetentionGet],
            ) as session:
                return RETENTION_DATA_TYPES

    @router.get(
        "/job/status",
        response_model=RetentionJobStatusResponse,
    )
    async def get_retention_job_status(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RetentionJobStatusResponse:
        """Get the status of the retention background job."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.RetentionJobView],
            ) as session:
                manager = get_retention_job_manager()
                if manager is None:
                    return RetentionJobStatusResponse(
                        running=False,
                        enabled=False,
                        interval_hours=24,
                        last_run=None,
                        next_run=None,
                    )
                status = manager.status()
                return RetentionJobStatusResponse(**status)

    @router.put(
        "/job/config",
        response_model=RetentionJobStatusResponse,
    )
    async def configure_retention_job(
        request: Request,
        config: RetentionJobConfigRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RetentionJobStatusResponse:
        """Configure the retention background job (enable/disable, set interval)."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.RetentionJobManage],
            ) as session:
                manager = get_retention_job_manager()
                if manager is None:
                    raise ValueError("Retention job manager is not running")

                if config.enabled is not None:
                    manager.set_enabled(config.enabled)
                if config.interval_hours is not None:
                    manager.set_interval(config.interval_hours)

                status = manager.status()
                return RetentionJobStatusResponse(**status)

    @router.post(
        "/job/run",
        response_model=PurgeAllResponse,
    )
    async def force_run_retention_job(
        request: Request,
        dry_run: bool = False,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PurgeAllResponse:
        """Force run the retention job immediately."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.RetentionJobManage],
            ) as session:
                # Use purge_all_old_data for the actual purge
                results = await purge_all_old_data(session, dry_run=dry_run)
                return PurgeAllResponse(
                    dry_run=dry_run,
                    results={k: PurgeResultDataType(**v) for k, v in results.items()},
                )

    return router


def get_invite_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Router for invite code management."""
    router = APIRouter(
        tags=["invites"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            403: {"description": "Access denied"},
        },
    )

    async def _get_invite_code_or_error(session, code_id: int):
        code = await invite_service.get_invite_code_by_id(session, code_id)
        if code is None:
            raise InviteError(ErrorCode.InviteCodeNotFound, "Invite code not found")
        return code

    def _serialize_invite_code(code) -> InviteCodeResponse:
        return InviteCodeResponse(
            id=code.id,
            code=code.code,
            creator_user_id=code.creator_user_id,
            max_uses=code.max_uses,
            use_count=code.use_count,
            is_active=code.is_active,
            created_at=code.created_at.isoformat() if code.created_at else "",
            expires_at=code.expires_at.isoformat() if code.expires_at else None,
            note=code.note,
        )

    @router.get(
        "/mode",
        response_model=InviteOnlyModeResponse,
    )
    async def get_invite_only_mode(
        request: Request,
    ) -> InviteOnlyModeResponse:
        """Get the current invite-only mode status (public endpoint)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                enabled = await invite_service.is_invite_only_mode(session)
                return InviteOnlyModeResponse(invite_only=enabled)

    @router.put(
        "/mode",
        response_model=InviteOnlyModeResponse,
    )
    async def set_invite_only_mode(
        request: Request,
        req: InviteOnlyModeRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteOnlyModeResponse:
        """Set the invite-only mode status (admin only)."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteOnlyModeSet],
            ) as session:
                await invite_service.set_invite_only_mode(session, req.invite_only)
                return InviteOnlyModeResponse(invite_only=req.invite_only)

    @router.get(
        "/validate/{code}",
        response_model=InviteCodeValidateResponse,
    )
    async def validate_invite_code(
        request: Request,
        code: str,
    ) -> InviteCodeValidateResponse:
        """Validate an invite code (public endpoint for registration)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                is_valid, message = await invite_service.validate_invite_code(
                    session, code
                )
                return InviteCodeValidateResponse(valid=is_valid, error=message)

    @router.get(
        "/codes",
        response_model=InviteCodeListResponse,
    )
    async def list_invite_codes(
        request: Request,
        include_inactive: bool = False,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteCodeListResponse:
        """List all invite codes created by the current user."""
        # Clamp client-supplied limit to a sane maximum to avoid unbounded queries.
        limit = min(limit, MAX_PAGE_LIMIT)
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeRead],
            ) as session:
                codes, total = await invite_service.get_user_invite_codes(
                    session,
                    token_payload["user_id"],
                    include_inactive=include_inactive,
                    limit=limit,
                    offset=offset,
                )
                return InviteCodeListResponse(
                    codes=[_serialize_invite_code(c) for c in codes],
                    total_count=total,
                    limit=limit,
                    offset=offset,
                )

    @router.post(
        "/codes",
        response_model=InviteCodeResponse,
        status_code=201,
    )
    async def create_invite_code(
        request: Request,
        req: InviteCodeCreateRequest,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteCodeResponse:
        """Create a new invite code."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeCreate],
            ) as session:
                expires_at = None
                if req.expires_at:
                    iso_value = req.expires_at.replace("Z", "+00:00")
                    expires_at = datetime.fromisoformat(iso_value)
                code = await invite_service.create_invite_code(
                    session,
                    creator_user_id=token_payload["user_id"],
                    max_uses=req.max_uses,
                    expires_at=expires_at,
                    note=req.note,
                )
                return _serialize_invite_code(code)

    @router.get(
        "/codes/{code_id}",
        response_model=InviteCodeResponse,
    )
    async def get_invite_code(
        request: Request,
        code_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteCodeResponse:
        """Get details of a specific invite code."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeRead],
            ) as session:
                code = await _get_invite_code_or_error(session, code_id)
                # Users can only view their own codes unless they have admin permission
                if code.creator_user_id != token_payload["user_id"]:
                    # Check if user has admin permission
                    from txwtf.core import user_has_permission

                    has_admin = await user_has_permission(
                        session,
                        token_payload["user_id"],
                        PermissionCode.InviteCodeAdmin,
                    )
                    if not has_admin:
                        raise PermissionError(
                            "Cannot view invite codes created by other users"
                        )
                return _serialize_invite_code(code)

    @router.delete(
        "/codes/{code_id}",
        response_model=InviteCodeResponse,
    )
    async def invalidate_invite_code(
        request: Request,
        code_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteCodeResponse:
        """Invalidate (deactivate) an invite code."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeInvalidate],
            ) as session:
                code = await _get_invite_code_or_error(session, code_id)
                if code.creator_user_id != token_payload["user_id"]:
                    from txwtf.core import user_has_permission

                    has_admin = await user_has_permission(
                        session,
                        token_payload["user_id"],
                        PermissionCode.InviteCodeAdmin,
                    )
                    if not has_admin:
                        raise PermissionError(
                            "Cannot invalidate invite codes created by other users"
                        )

                updated = await invite_service.invalidate_invite_code(
                    session, code_id, token_payload["user_id"]
                )
                return _serialize_invite_code(updated)

    @router.post(
        "/codes/{code_id}/reactivate",
        response_model=InviteCodeResponse,
    )
    async def reactivate_invite_code(
        request: Request,
        code_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteCodeResponse:
        """Reactivate a deactivated invite code."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeInvalidate],
            ) as session:
                code = await _get_invite_code_or_error(session, code_id)
                if code.creator_user_id != token_payload["user_id"]:
                    from txwtf.core import user_has_permission

                    has_admin = await user_has_permission(
                        session,
                        token_payload["user_id"],
                        PermissionCode.InviteCodeAdmin,
                    )
                    if not has_admin:
                        raise PermissionError(
                            "Cannot reactivate invite codes created by other users"
                        )

                updated = await invite_service.reactivate_invite_code(
                    session, code_id, token_payload["user_id"]
                )
                return _serialize_invite_code(updated)

    @router.get(
        "/codes/{code_id}/uses",
        response_model=InviteCodeUsesResponse,
    )
    async def get_invite_code_uses(
        request: Request,
        code_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> InviteCodeUsesResponse:
        """Get the list of users who used a specific invite code."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeRead],
            ) as session:
                code = await _get_invite_code_or_error(session, code_id)
                if code.creator_user_id != token_payload["user_id"]:
                    from txwtf.core import user_has_permission

                    has_admin = await user_has_permission(
                        session,
                        token_payload["user_id"],
                        PermissionCode.InviteCodeAdmin,
                    )
                    if not has_admin:
                        raise PermissionError(
                            "Cannot view uses of invite codes created by other users"
                        )

                uses, total = await invite_service.get_invite_code_uses(
                    session,
                    code_id,
                    limit=limit,
                    offset=offset,
                )
                return InviteCodeUsesResponse(
                    uses=[
                        InviteCodeUseResponse(
                            id=u["id"],
                            user_id=u["user_id"],
                            username=u["username"],
                            name=u["name"],
                            avatar_url=u.get("avatar_url"),
                            used_at=u["used_at"],
                        )
                        for u in uses
                    ],
                    total_count=total,
                    limit=limit,
                    offset=offset,
                )

    @router.get(
        "/stats",
        response_model=InviteCodeStatsResponse,
    )
    async def get_invite_stats(
        request: Request,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> InviteCodeStatsResponse:
        """Get invite code statistics for the current user."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeRead],
            ) as session:
                stats = await invite_service.get_user_invite_stats(
                    session, token_payload["user_id"]
                )
                return InviteCodeStatsResponse(**stats)

    @router.get(
        "/chain/{user_id}",
        response_model=List[int],
    )
    async def get_user_invite_chain(
        request: Request,
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[int]:
        """Get the invite chain for a user (who invited them, and so on)."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.InviteCodeAdmin],
            ) as session:
                chain = await invite_service.get_invite_chain(session, user_id)
                return chain

    @router.get(
        "/invited/{user_id}",
        response_model=List[int],
    )
    async def get_users_invited_by(
        request: Request,
        user_id: int,
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[int]:
        """Get list of user IDs invited by a specific user."""
        async with map_txwtf_errors():
            # Allow users to see their own invites or require admin permission
            if user_id != token_payload["user_id"]:
                async with get_session(
                    engine,
                    user_id=token_payload["user_id"],
                    required_perms=[PermissionCode.InviteCodeAdmin],
                ) as session:
                    invited = await invite_service.get_invited_users(session, user_id)
                    return invited
            else:
                async with get_session(
                    engine,
                    user_id=token_payload["user_id"],
                    required_perms=[PermissionCode.InviteCodeRead],
                ) as session:
                    invited = await invite_service.get_invited_users(session, user_id)
                    return invited

    return router


description = """
# txwtf api
TXWTF CFOS backend. Provides user registration, authentication,
authorization, banking ledger and exchange functionality.
"""


def create_app(
    jwt_secret: str = None,
    jwt_algorithm: str = None,
    db_url: str = None,
    origins: list = None,
    on_startup: callable = None,
    redis_url: str = None,
    reset_db_on_startup: bool = False,
    use_null_pool: bool = None,
    smtp_host: str = None,
    smtp_port: int = None,
    smtp_user: str = None,
    smtp_password: str = None,
    smtp_from_address: str = None,
    smtp_from_name: str = None,
    miab_api_url: str = None,
    miab_admin_email: str = None,
    miab_admin_password: str = None,
    miab_default_domain: str = None,
    square_application_id: str = None,
    square_access_token: str = None,
    square_location_id: str = None,
    square_webhook_key: str = None,
    square_environment: str = None,
    square_enabled: str = None,
    scrip_cents_per_scrip: int = None,
    scrip_grace_days: int = None,
    disable_background_jobs: bool = None,
    web_dir: str = None,
) -> FastAPI:

    start_time = datetime.now(timezone.utc)

    # TODO: use pydantic settings and dotenv instead, remove decouple
    if jwt_algorithm is None:
        jwt_algorithm = config("TXWTF_API_JWT_ALGO", default=DEFAULT_JWT_ALGORITHM)
    if jwt_secret is None:
        jwt_secret = config("TXWTF_API_JWT_SECRET", default=None)
        if jwt_secret is None:
            # A missing secret used to silently default to a fresh random
            # secret on every start, which invalidates all existing sessions
            # on restart. Require an explicit secret in production; only fall
            # back to an ephemeral one (loudly) in dev/test.
            env = str(config("TXWTF_ENV", default="")).strip().lower()
            debug = str(config("TXWTF_DEBUG", default="")).strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            test_mode = config("TXWTF_TEST_MODE", default="0") == "1"
            is_production = env in ("production", "prod") and not (debug or test_mode)
            if is_production:
                raise RuntimeError(
                    "TXWTF_API_JWT_SECRET must be set when TXWTF_ENV=production. "
                    "Refusing to start with a randomly generated secret that "
                    "would invalidate all sessions on every restart."
                )
            logger.warning(
                "TXWTF_API_JWT_SECRET is not set; generating an ephemeral JWT "
                "secret. All sessions will be invalidated when the process "
                "restarts. Set TXWTF_API_JWT_SECRET to persist sessions. "
                "(This is a hard error when TXWTF_ENV=production.)"
            )
            jwt_secret = gen_secret()
    # Verification and reset codes are stored as hashes keyed from this
    # secret, so key them from the secret the app actually runs with, however
    # it was supplied (argument, --jwt-secret/TXWTF_JWT_SECRET, or
    # TXWTF_API_JWT_SECRET).
    txwtf.core.set_code_hmac_key(jwt_secret)
    # Private files under /uploads are served only with URLs signed by a key
    # derived from this secret (txwtf.core.upload_access).
    from txwtf.core import upload_access

    upload_access.set_upload_signing_key(jwt_secret)
    if db_url is None:
        db_url = config("TXWTF_API_DB_URL", default="sqlite+aiosqlite://")
    if use_null_pool is None:
        # Default to NullPool in test mode to avoid connection caching issues
        use_null_pool = config("TXWTF_TEST_MODE", default="0") == "1"

    # Auto-detect disable_background_jobs from env var if not explicitly set
    if disable_background_jobs is None:
        disable_background_jobs = os.environ.get(
            "TXWTF_DISABLE_BG_JOBS", ""
        ).lower() in ("1", "true")

    engine = get_engine(db_url, use_null_pool=use_null_pool)
    from txwtf.core.request_log import (
        RequestLogWriter,
        get_request_log_writer,
        set_request_log_writer,
    )

    # Batches every 2s on PostgreSQL/MySQL. On SQLite every session shares
    # one connection, so rows are written at the end of each request instead
    # (write-through, flush_seconds 0), as they were before batching.
    _default_flush = "0" if engine.dialect.name == "sqlite" else "2"
    from txwtf.core.traffic import TrafficCounters, set_traffic_counters

    # TA2's traffic series: counted from every request-log row and written
    # to traffic_point_10s whenever the request log flushes.
    traffic_counters = TrafficCounters(engine)

    request_log_writer = RequestLogWriter(
        engine,
        flush_seconds=float(
            config("TXWTF_REQUEST_LOG_FLUSH_SECONDS", default=_default_flush)
        ),
        max_queue=int(config("TXWTF_REQUEST_LOG_MAX_QUEUE", default="20000")),
        truncate_addresses=config(
            "TXWTF_REQUEST_LOG_TRUNCATE_ADDRESSES", default=False, cast=bool
        ),
    )
    request_log_writer.traffic = traffic_counters
    # TA7: distinct clients per country and hour, for the public figures'
    # threshold. Hashed with a key every node derives alike.
    from txwtf.core.public_stats import get_distinct_clients

    traffic_counters.clients = get_distinct_clients()
    if jwt_secret:
        traffic_counters.clients.set_key(jwt_secret)

    # Import jobs here to avoid circular imports
    from txwtf.core.jobs import (
        start_stats_job,
        stop_stats_job,
        start_user_status_job,
        stop_user_status_job,
        start_wallet_job_manager,
        stop_wallet_job_manager,
        start_quota_contract_job,
        stop_quota_contract_job,
        start_post_expiration_job,
        stop_post_expiration_job,
        start_content_retention_job,
        stop_content_retention_job,
        start_guest_idle_job,
        stop_guest_idle_job,
        start_call_sweep_job,
        stop_call_sweep_job,
        start_monetization_payout_job,
        stop_monetization_payout_job,
        start_federation_outbox_job,
        stop_federation_outbox_job,
        start_federation_sync_job,
        stop_federation_sync_job,
        start_federation_reconcile_job,
        stop_federation_reconcile_job,
        EmojiImageCopyJobManager,
    )
    from txwtf.core.events import init_event_bus, shutdown_event_bus
    from txwtf.core.storage import (
        backend_storage_config,
        init_storage_backend,
        shutdown_storage_backend,
        get_storage_config,
    )
    from txwtf.core.notification_email import (
        start_notification_email_job,
        stop_notification_email_job,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Launching API")
        if reset_db_on_startup:
            await reset_db(engine)
        await init_db(engine)  # TODO: flag for init or something
        await ensure_system_user(engine)  # Ensure system user exists for FK constraints
        # Settings (LC2): the whole table into memory, mirrored into the state
        # tree. It listens on the bus once the bus is up, below.
        from txwtf.core import settings as settings_tree

        settings_store = await settings_tree.start(engine, listen_bus=False)

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            # Disable email deliverability verification for now to
            # help with testing
            await set_setting(session, "email_validate_deliv_enabled", 0)

            # Warn if this deployment never got a home domain. It silently
            # defaults to "localhost", and the OIDC issuer is derived from it,
            # so the provider comes up looking healthy -- discovery responds,
            # JWKS serves a real key -- while advertising every endpoint under
            # https://localhost. No relying party can use that, and any ID
            # token it issued would carry the wrong `iss`.
            #
            # This shipped to production exactly that way, and nothing in the
            # deploy complained, so make it say something.
            try:
                from txwtf.core.federation import get_local_domain
                from txwtf.core.defaults import FEDERATION_LOCAL_DOMAIN

                _local_domain = await get_local_domain(session)
                if _local_domain == FEDERATION_LOCAL_DOMAIN:
                    logger.warning(
                        "Home domain is unset, defaulting to %r. The OIDC "
                        "issuer is derived from it, so discovery will "
                        "advertise https://%s and no relying party will be "
                        "able to use this provider. Set TXWTF_LOCAL_DOMAIN "
                        "or the federation.local_domain setting.",
                        _local_domain,
                        _local_domain,
                    )
            except Exception as exc:  # pragma: no cover - never block startup
                logger.debug("Could not check local domain: %s", exc)

            # A rate-limit bypass must never be silent: it is meant to be
            # temporary (a conformance or load run) and is easy to leave on.
            from txwtf.core.ratelimit import exempt_identities

            _exempt = exempt_identities()
            if _exempt:
                logger.warning(
                    "Rate limiting is DISABLED for %d client address(es): %s. "
                    "This is set by TXWTF_RATE_LIMIT_EXEMPT_IPS and is "
                    "intended to be temporary.",
                    len(_exempt),
                    ", ".join(sorted(_exempt)),
                )

            # Ensure default group has all expected permissions (for upgrades)
            await txwtf.core.get_default_group(session)
            # Backfill: add any user with no group membership to the
            # default user group so they inherit the user permission
            # set (needed for e.g. creating their own mailbox).
            try:
                added = await txwtf.core.backfill_users_into_default_group(session)
                if added:
                    logger.info("Backfilled %d user(s) into default group", added)
            except Exception as exc:
                logger.warning("Default-group backfill failed: %s", exc)
            # Ensure default admin group has all admin permissions (for upgrades).
            await txwtf.core.get_or_create_admin_group(session)
            # The guests group and the guest salt (CALLS_AND_GUESTS.md, C1a),
            # made here so concurrent first sign-ins don't race to make them.
            try:
                from txwtf.core.guests import ensure_guest_setup

                await ensure_guest_setup(session)
            except Exception:
                logger.exception("Failed to set up guest accounts")

        # Seed SMTP settings from CLI/env args into DB (CLI takes precedence)
        if any(
            v is not None
            for v in [
                smtp_host,
                smtp_port,
                smtp_user,
                smtp_password,
                smtp_from_address,
                smtp_from_name,
            ]
        ):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if smtp_host is not None:
                    await set_setting(session, "email", "smtp", "host", smtp_host)
                if smtp_port is not None:
                    await set_setting(session, "email", "smtp", "port", str(smtp_port))
                if smtp_user is not None:
                    await set_setting(session, "email", "smtp", "username", smtp_user)
                if smtp_password is not None:
                    await set_setting(
                        session, "email", "smtp", "password", smtp_password
                    )
                if smtp_from_address is not None:
                    await set_setting(
                        session, "email", "smtp", "from_address", smtp_from_address
                    )
                if smtp_from_name is not None:
                    await set_setting(
                        session, "email", "smtp", "from_name", smtp_from_name
                    )
                logger.info("SMTP settings seeded from CLI/env args")

        # Seed Mail-in-a-Box admin settings from CLI/env args into DB
        if any(
            v is not None
            for v in [
                miab_api_url,
                miab_admin_email,
                miab_admin_password,
                miab_default_domain,
            ]
        ):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if miab_api_url is not None:
                    await set_setting(
                        session, "miab", "api_url", miab_api_url.rstrip("/")
                    )
                if miab_admin_email is not None:
                    await set_setting(session, "miab", "admin_email", miab_admin_email)
                if miab_admin_password is not None:
                    await set_setting(
                        session, "miab", "admin_password", miab_admin_password
                    )
                if miab_default_domain is not None:
                    await set_setting(
                        session, "miab", "default_domain", miab_default_domain
                    )
                logger.info("Mail-in-a-Box settings seeded from CLI/env args")

        # Seed Square / scrip settings from CLI/env args into DB
        if any(
            v is not None
            for v in [
                square_application_id,
                square_access_token,
                square_location_id,
                square_webhook_key,
                square_environment,
                square_enabled,
                scrip_cents_per_scrip,
                scrip_grace_days,
            ]
        ):
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if square_application_id is not None:
                    await set_setting(
                        session, "square", "application_id", square_application_id
                    )
                if square_access_token is not None:
                    await set_setting(
                        session, "square", "access_token", square_access_token
                    )
                if square_location_id is not None:
                    await set_setting(
                        session, "square", "location_id", square_location_id
                    )
                if square_webhook_key is not None:
                    await set_setting(
                        session, "square", "webhook_signature_key", square_webhook_key
                    )
                if square_environment is not None:
                    await set_setting(
                        session, "square", "environment", square_environment
                    )
                if square_enabled is not None:
                    # Normalise to canonical "true"/"false"
                    s = str(square_enabled).strip().lower()
                    val = "true" if s in ("1", "true", "yes", "on") else "false"
                    await set_setting(session, "square", "enabled", val)
                if scrip_cents_per_scrip is not None:
                    await set_setting(
                        session,
                        "scrip",
                        "cents_per_scrip",
                        str(int(scrip_cents_per_scrip)),
                    )
                if scrip_grace_days is not None:
                    await set_setting(
                        session, "scrip", "grace_days", str(int(scrip_grace_days))
                    )
                logger.info("Square / scrip settings seeded from CLI/env args")

        # Ensure the default 50-SCRIP-for-$10 top-up SKU exists. Admins
        # can rename it, disable it, or push it to Square later via
        # POST /admin/billing/skus/SCRIP_50/square/sync.
        try:
            from decimal import Decimal as _Decimal
            from txwtf.core.billing import upsert_sku as _upsert_sku
            from txwtf.core.model import SKUKind as _SKUKind

            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await _upsert_sku(
                    session,
                    code="SCRIP_50",
                    kind=_SKUKind.SCRIP_PACK,
                    name="50 SCRIP",
                    description=(
                        "50 SCRIP for $10 — base top-up bundle " "(5 SCRIP per dollar)."
                    ),
                    price_cents=1000,
                    currency="USD",
                    scrip_amount=_Decimal("50"),
                    enabled=True,
                )
                await session.commit()
                logger.info("Default SCRIP_50 top-up SKU ensured")
        except Exception:
            # Don't block startup over a SKU seed; admin can create it
            # by hand if the billing tables aren't migrated yet.
            logger.exception("Failed to seed default SCRIP_50 SKU")

        # Ensure the platform treasury account and monetization/fee settings
        # exist. The treasury (__treasury__) collects tip/unlock/DM fees and
        # promotion spend; monetized accounts are paid a share of it.
        try:
            from txwtf.core.scrip import (
                ensure_treasury_account as _ensure_treasury_account,
                ensure_monetization_settings as _ensure_monetization_settings,
            )

            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await _ensure_treasury_account(session)
                await _ensure_monetization_settings(session)
                await session.commit()
                logger.info("Treasury account and monetization settings ensured")
        except Exception:
            # Don't block startup; these are seeded lazily on first use too.
            logger.exception("Failed to seed treasury / monetization settings")

        # Ensure the reserved __dislike__ emoji exists for the thumbs-down /
        # content-scoring signal (POST_TYPES feature 7). Created lazily on first
        # dislike too, but seeding here keeps the emoji id stable from startup.
        try:
            from txwtf.core.social import ensure_dislike_emoji as _ensure_dislike_emoji

            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await _ensure_dislike_emoji(session)
                await session.commit()
                logger.info("Reserved dislike emoji ensured")
        except Exception:
            logger.exception("Failed to seed reserved dislike emoji")

        # Seed the standard (unicode) emoji set so shortcodes like
        # :chart_with_upwards_trend: render as native glyphs. Idempotent:
        # inserts missing standard emojis and backfills unicode onto
        # plain reaction-emoji rows without touching custom image emojis.
        try:
            from txwtf.core.social import seed_standard_emojis as _seed_emojis

            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                counts = await _seed_emojis(session)
            if counts.get("created") or counts.get("backfilled"):
                logger.info(
                    "Standard emojis seeded: %s created, %s backfilled",
                    counts.get("created", 0),
                    counts.get("backfilled", 0),
                )
        except Exception:
            # Don't block startup over emoji seeding.
            logger.exception("Failed to seed standard emojis")

        # Create the OIDC signing key up front. Generated lazily it would be
        # minted by whichever request needs it first — including the anonymous
        # /.well-known/jwks.json, where concurrent first-boot requests can each
        # generate and persist their own key (and pay an RSA keygen on the
        # event loop).
        try:
            from txwtf.core.oidc import ensure_oidc_signing_key

            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await ensure_oidc_signing_key(session)
        except Exception:
            # Don't block startup; the lazy path still works.
            logger.exception("Failed to ensure the OIDC signing key")
        # The same for the call-signing key (Ed25519; CALLS_AND_GUESTS.md).
        try:
            from txwtf.core.call_tokens import ensure_call_signing_key

            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await ensure_call_signing_key(session)
        except Exception:
            logger.exception("Failed to ensure the calls signing key")

        # Run optional startup callback (e.g., for test data setup)
        if on_startup is not None:
            await on_startup(engine)

        # Initialize cluster coordination (leader election for singleton jobs).
        # Disabled by default (TXWTF_CLUSTER_MODE); when off, the lease reports
        # this node as leader so every background job runs as before.
        _redis_url = redis_url or config(
            "TXWTF_REDIS_URL", default="redis://localhost:6379"
        )
        from txwtf.core.cluster import init_cluster, LeaderLease

        _coordinator = await init_cluster(redis_url=_redis_url)
        _jobs_lease = None
        if _coordinator.enabled:
            _jobs_lease = LeaderLease(
                "singleton-jobs", ttl_seconds=15, redis_client=_coordinator.redis
            )
            await _jobs_lease.start()
        app._jobs_lease = _jobs_lease

        # Cluster node registry heartbeat (observability). Only when clustered
        # so single-node/test boots keep their existing behavior unchanged.
        app._cluster_heartbeat = None
        if _coordinator.enabled:
            from txwtf.core.cluster import get_node_id
            from txwtf.core.cluster_registry import ClusterHeartbeat

            _heartbeat = ClusterHeartbeat(
                engine,
                get_node_id(),
                redis_client=_coordinator.redis,
                region=config("TXWTF_REGION", default=None),
                version=config("TXWTF_VERSION", default=None),
                role_flags=config("TXWTF_NODE_ROLES", default="web"),
                leader_lease=_jobs_lease,
                ttl_seconds=30,
            )
            await _heartbeat.start()
            app._cluster_heartbeat = _heartbeat

        def _gate(manager):
            """Attach the singleton-jobs lease so only the leader executes."""
            if manager is not None and _jobs_lease is not None:
                manager._leader_lease = _jobs_lease
            return manager

        if not disable_background_jobs:
            # Start background stats job
            # The job manager now properly handles shutdown and won't cause
            # race conditions even if the engine is disposed
            _gate(await start_stats_job(engine, interval_seconds=60))

            # Start user status job for AWAY detection
            _gate(await start_user_status_job(engine, interval_seconds=30))

            # Start notification email job (every 5 minutes)
            _gate(await start_notification_email_job(engine, interval_minutes=5))

            # Start wallet job manager for deposits/withdrawals
            wallet_interval = int(config("TXWTF_WALLET_JOB_INTERVAL", default="30"))
            _gate(
                await start_wallet_job_manager(engine, interval_seconds=wallet_interval)
            )

            # Start quota-contract daily-charge job (default: every 24h)
            quota_interval = int(config("TXWTF_QUOTA_JOB_INTERVAL", default="86400"))
            _gate(
                await start_quota_contract_job(engine, interval_seconds=quota_interval)
            )

            # Start disappearing-post expiration job (POST_TYPES feature)
            post_exp_interval = int(
                config("TXWTF_POST_EXPIRATION_JOB_INTERVAL", default="60")
            )
            _gate(
                await start_post_expiration_job(
                    engine, interval_seconds=post_exp_interval
                )
            )

            # Start content-retention sweep job (local public + per-peer + private)
            content_retention_interval = int(
                config(
                    "TXWTF_CONTENT_RETENTION_JOB_INTERVAL",
                    default=str(RETENTION_SWEEP_INTERVAL_SECONDS),
                )
            )
            _gate(
                await start_content_retention_job(
                    engine, interval_seconds=content_retention_interval
                )
            )

            # Start the guest idle-removal job (CALLS_AND_GUESTS.md, C1a)
            guest_idle_interval = int(
                config(
                    "TXWTF_GUEST_IDLE_JOB_INTERVAL",
                    default=str(GUESTS_IDLE_JOB_INTERVAL_SECONDS),
                )
            )
            _gate(
                await start_guest_idle_job(engine, interval_seconds=guest_idle_interval)
            )

            # Start the call sweep (CALLS_AND_GUESTS.md, C1c): rings that ran
            # out, and calls nobody answered.
            call_sweep_interval = int(
                config("TXWTF_CALL_SWEEP_JOB_INTERVAL", default="5")
            )
            _gate(
                await start_call_sweep_job(engine, interval_seconds=call_sweep_interval)
            )

            # Start monetization revenue-share payout job (POST_TYPES feature 16)
            monetization_interval = int(
                config("TXWTF_MONETIZATION_JOB_INTERVAL", default="3600")
            )
            _gate(
                await start_monetization_payout_job(
                    engine, interval_seconds=monetization_interval
                )
            )

            # Start federation outbox drain job (durable push delivery)
            fed_outbox_interval = int(
                config("TXWTF_FEDERATION_OUTBOX_JOB_INTERVAL", default="30")
            )
            _gate(
                await start_federation_outbox_job(
                    engine, interval_seconds=fed_outbox_interval
                )
            )

            # Start federation feed sync job (subscriptions + anti-entropy pull)
            fed_sync_interval = int(
                config("TXWTF_FEDERATION_SYNC_JOB_INTERVAL", default="300")
            )
            _gate(
                await start_federation_sync_job(
                    engine, interval_seconds=fed_sync_interval
                )
            )

            # Start federation reserve reconciliation job (drift detection)
            fed_reconcile_interval = int(
                config("TXWTF_FEDERATION_RECONCILE_JOB_INTERVAL", default="3600")
            )
            _gate(
                await start_federation_reconcile_job(
                    engine, interval_seconds=fed_reconcile_interval
                )
            )
        else:
            logger.info("Background jobs disabled")

        # Initialize event bus (always needed for inter-component communication)
        broker_type = config("TXWTF_BROKER_TYPE", default="memory")
        kafka_servers = config("TXWTF_KAFKA_SERVERS", default="localhost:9092")
        kafka_group_id = config("TXWTF_KAFKA_GROUP_ID", default="txwtf")

        await init_event_bus(
            backend_type=broker_type,
            redis_url=_redis_url,
            kafka_servers=kafka_servers,
            kafka_group_id=kafka_group_id,
        )
        # Other workers' settings changes arrive on the bus.
        await settings_tree.listen(settings_store)

        # Initialize storage backend for file uploads (always needed)
        await init_storage_backend(backend_storage_config(config))

        # Copy custom emoji images still only off-site into that storage:
        # shortly after every start (so each deploy backfills whatever an
        # older release left off-site), then hourly. Started after the
        # storage backend, which it writes to. The app owns the instance.
        app._emoji_copy_job = None
        if not disable_background_jobs:
            app._emoji_copy_job = _gate(
                EmojiImageCopyJobManager(
                    engine,
                    interval_seconds=int(
                        config("TXWTF_EMOJI_COPY_JOB_INTERVAL", default="3600")
                    ),
                )
            )
            await app._emoji_copy_job.start()

        # TA2: roll the traffic series up, on the leader only.
        app._traffic_rollup_job = None
        if not disable_background_jobs:
            from txwtf.core.jobs import TrafficRollupJobManager

            app._traffic_rollup_job = _gate(
                TrafficRollupJobManager(
                    engine,
                    interval_seconds=int(
                        config("TXWTF_TRAFFIC_ROLLUP_INTERVAL", default="60")
                    ),
                )
            )
            await app._traffic_rollup_job.start()

        # FreeIPA (docs/roadmap/FREEIPA_INTEGRATION.md): reconcile what each
        # commit changes a moment after it lands, and everything every 15
        # minutes on the leader. Both do nothing while freeipa.enabled is off.
        app._freeipa_sync_job = None
        if not disable_background_jobs:
            from txwtf.core import freeipa_sync
            from txwtf.core.jobs import FreeIPASyncJobManager

            freeipa_sync.install_change_hooks(engine)
            app._freeipa_sync_job = _gate(
                FreeIPASyncJobManager(
                    engine,
                    interval_seconds=int(
                        config("TXWTF_FREEIPA_SYNC_JOB_INTERVAL", default="900")
                    ),
                )
            )
            await app._freeipa_sync_job.start()

        app._engine = engine
        app._jwt_secret = jwt_secret
        app._jwt_algorithm = jwt_algorithm
        # Batched request logging (txwtf.core.request_log): the middleware
        # holds this app's writer; the module-level one is what the rate
        # limiter logs its 429s through.
        from txwtf.core.traffic import route_groups

        traffic_counters.groups = route_groups(app.routes)
        set_traffic_counters(traffic_counters)
        request_log_writer.start()
        set_request_log_writer(request_log_writer)
        # Readiness state for load-balancer health checks. Flips to draining on
        # shutdown so the LB stops routing new requests before we tear down.
        app._ready = True
        app._draining = False

        yield

        # Begin graceful drain: fail readiness immediately so the LB removes
        # this node from rotation while in-flight requests finish.
        app._draining = True
        app._ready = False

        if not disable_background_jobs:
            # Stop background stats job with graceful shutdown
            # The job manager will wait for any in-progress executions to complete
            await stop_stats_job()

            # Stop user status job
            await stop_user_status_job()

            # Stop notification email job
            await stop_notification_email_job()

            # Stop wallet job manager
            await stop_wallet_job_manager()

            # Stop quota-contract daily-charge job
            await stop_quota_contract_job()

            # Stop disappearing-post expiration job
            await stop_post_expiration_job()

            # Stop content-retention sweep job
            await stop_content_retention_job()

            # Stop the guest idle-removal job
            await stop_guest_idle_job()

            # Stop the call sweep
            await stop_call_sweep_job()

            # Stop monetization payout job
            await stop_monetization_payout_job()

            # Stop federation outbox drain job
            await stop_federation_outbox_job()
            await stop_federation_sync_job()

            # Stop federation reserve reconciliation job
            await stop_federation_reconcile_job()

            # Stop the emoji image copy job
            if app._emoji_copy_job is not None:
                await app._emoji_copy_job.stop()
            if getattr(app, "_traffic_rollup_job", None) is not None:
                await app._traffic_rollup_job.stop()
            if getattr(app, "_freeipa_sync_job", None) is not None:
                await app._freeipa_sync_job.stop()
                from txwtf.core import freeipa_sync

                await freeipa_sync.remove_change_hooks()

        # Write the request log's last rows before the engine goes away.
        await request_log_writer.stop()
        if get_request_log_writer() is request_log_writer:
            set_request_log_writer(None)
        from txwtf.core.traffic import get_traffic_counters

        if get_traffic_counters() is traffic_counters:
            set_traffic_counters(None)

        # Always shutdown event bus and storage
        await settings_tree.stop(engine)
        await shutdown_event_bus()
        await shutdown_storage_backend()

        # Release cluster leadership and tear down the coordinator.
        from txwtf.core.cluster import shutdown_cluster

        if getattr(app, "_cluster_heartbeat", None) is not None:
            await app._cluster_heartbeat.stop()
        if getattr(app, "_jobs_lease", None) is not None:
            await app._jobs_lease.stop()
        await shutdown_cluster()

        # Dispose any read-replica engine pools opened for read routing.
        from txwtf.core.db import dispose_read_engines

        await dispose_read_engines()

        logger.info("Shutting down API")
        await engine.dispose()

    # Normalize BEFORE mutating: ``create_app()``/``launch()`` default to
    # ``origins=None``; calling ``.extend`` on ``None`` would crash app startup.
    # When unset, fall back to the safe localhost dev allowlist (never "*").
    origins = list(CORS_ORIGINS) if origins is None else list(origins)
    origins.extend(CORS_ORIGINS)
    # De-duplicate while preserving order (dev defaults may already be present).
    origins = list(dict.fromkeys(origins))

    app = FastAPI(
        lifespan=lifespan,
        title="txwtf",
        summary="A library for backend services.",
        version=txwtf_version,
        description=description,
        contact={
            "name": "Joe Rivera",
            "url": "https://jriv.us",
            "email": "j@jriv.us",
        },
        license_info={
            "name": "MIT",
            "url": "https://opensource.org/license/mit",
        },
    )
    # CORS: ``allow_origins=["*"]`` combined with ``allow_credentials=True`` is
    # both invalid (browsers reject it) and unsafe, so the two are never mixed.
    # When no explicit allowlist is configured, fall back to a safe localhost
    # dev default instead of a wildcard. When a wildcard IS requested, force
    # credentials off so cross-origin credentialed requests are not exposed.
    # (``origins`` is already normalized to a non-empty list above.)
    allow_credentials = True
    if "*" in origins:
        allow_credentials = False

    # Add request logging middleware. Rows are written in batches by
    # request_log_writer (started and stopped in the lifespan).
    app._request_log_writer = request_log_writer
    app.add_middleware(
        RequestLoggingMiddleware, engine=engine, writer=request_log_writer
    )

    # Add user activity tracking middleware
    app.add_middleware(UserActivityMiddleware, engine=engine, jwt_secret=jwt_secret)

    # Country deny/allow policy, just inside the rate limiter: a flood from a
    # refused country is throttled before it costs a geolocation or a session
    # lookup, and a refusal is answered before the session lookups and the
    # handler inside. It logs its own refusals, as the rate limiter does.
    app.add_middleware(
        CountryPolicyMiddleware,
        engine=engine,
        jwt_secret=jwt_secret,
        jwt_algorithm=jwt_algorithm,
    )
    app.add_exception_handler(CountryRefusedError, country_refused_handler)

    # Rate limiting. Added last so it wraps the others and runs FIRST on the
    # way in (Starlette applies middleware in reverse registration order):
    # a flood should be rejected before it costs a request-log write, a
    # session lookup, or a password hash.
    app.add_middleware(RateLimitMiddleware)

    app.add_middleware(FrontendNoCacheMiddleware)

    # CORS is added LAST so it is the outermost layer. Two reasons. A response
    # another middleware produces itself -- above all the rate limiter's 429 --
    # must still carry Access-Control-Allow-Origin, or a browser client (the
    # wasm builds calling /oauth/token, /oauth/device_authorization and
    # /user/login/oidc cross-origin) sees an unreadable network error instead
    # of a 429 with Retry-After. And a preflight is answered before it spends
    # a rate-limit token or a request-log write.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/", tags=["root"])
    async def read_root() -> InfoSchema:
        return InfoSchema(
            message="txwtf v{} - {}".format(txwtf_version, start_time),
            version=txwtf_version,
            start_time=start_time,
        )

    @app.get("/health", tags=["root"])
    async def health_check():
        """Health check endpoint for container orchestration. ``mode`` is how this
        process reaches libcvc (txwtf.cvc): ``plain`` or ``hosted`` (in arisrvx)."""
        return {"status": "healthy", "mode": txwtf.cvc.mode()}

    @app.get("/healthz", tags=["root"])
    async def liveness_check():
        """Kubernetes-style liveness probe.

        Returns 200 as long as the process is running and able to serve
        requests. Does not touch backing services, so a transient DB/Redis
        blip does not cause the orchestrator to kill an otherwise-healthy pod.
        """
        from txwtf.core.cluster import get_node_id

        return {"status": "alive", "node": get_node_id()}

    @app.get("/readyz", tags=["root"])
    async def readiness_check(response: Response):
        """Kubernetes-style readiness probe.

        Reports whether this node should receive traffic: the database must be
        reachable and the node must not be draining for shutdown. The load
        balancer routes only to ``readyz``-passing nodes.
        """
        from txwtf.core.cluster import get_node_id, get_cluster
        from sqlalchemy import text

        checks = {"database": False, "draining": bool(getattr(app, "_draining", False))}
        # DB reachability
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await session.execute(text("SELECT 1"))
            checks["database"] = True
        except Exception as exc:  # pragma: no cover - env dependent
            logger.warning("readyz: database check failed: %s", exc)

        # Redis reachability (only meaningful in cluster mode)
        coordinator = get_cluster()
        if coordinator.enabled:
            checks["redis"] = False
            try:
                await coordinator.redis.ping()
                checks["redis"] = True
            except Exception as exc:  # pragma: no cover - env dependent
                logger.warning("readyz: redis check failed: %s", exc)

        ready = (
            checks["database"] and not checks["draining"] and checks.get("redis", True)
        )
        if not ready:
            response.status_code = 503
        return {
            "status": "ready" if ready else "not_ready",
            "node": get_node_id(),
            "checks": checks,
        }

    @app.get("/admin/cluster/nodes", tags=["admin"])
    async def list_cluster_nodes(
        token_payload: Annotated[
            JWTBearer, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ):
        """List cluster member nodes with derived liveness (admin surface).

        Returns the durable ``ClusterNode`` registry overlaid with live Redis
        heartbeats so the admin dashboard can show cluster health. Requires the
        ``StatsJobView`` permission (read-only operational visibility).
        """
        from txwtf.core.cluster import get_cluster, get_node_id
        from txwtf.core import cluster_registry

        async with map_txwtf_errors():
            # Permission check via a gated session.
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.StatsJobView],
            ):
                pass
        coordinator = get_cluster()
        nodes = await cluster_registry.list_nodes(
            engine, redis_client=coordinator.redis if coordinator.enabled else None
        )
        return {
            "cluster_enabled": coordinator.enabled,
            "this_node": get_node_id(),
            "nodes": nodes,
        }

    # Short link redirect endpoint
    @app.get("/l/{short_code}", tags=["links"])
    async def redirect_short_link(
        short_code: str,
        request: Request,
    ):
        """Redirect a short link to its original URL and track the click."""
        from fastapi.responses import RedirectResponse, HTMLResponse
        from txwtf.core import links as link_service
        from txwtf.core.geo import lookup_ip

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            # First check if link exists at all (including disabled)
            shortened = await link_service.get_shortened_url_by_code(
                session, short_code, include_disabled=True
            )

            if not shortened:
                raise HTTPException(404, "Link not found")

            # If link is disabled (deleted), show a "link gone" page
            if not shortened.enabled:
                html_content = """
                <!DOCTYPE html>
                <html lang="en">
                <head>
                    <meta charset="UTF-8">
                    <meta name="viewport" content="width=device-width, initial-scale=1.0">
                    <title>Link No Longer Available - TX.WTF</title>
                    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bulma@1.0.0/css/bulma.min.css">
                    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
                    <style>
                        body { background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%); min-height: 100vh; }
                        .hero { min-height: 100vh; }
                    </style>
                </head>
                <body>
                    <section class="hero is-fullheight">
                        <div class="hero-body">
                            <div class="container has-text-centered">
                                <div class="box" style="max-width: 500px; margin: 0 auto; background: rgba(255,255,255,0.1); border: 1px solid rgba(255,255,255,0.2);">
                                    <span class="icon is-large has-text-warning mb-4">
                                        <i class="fas fa-link-slash fa-3x"></i>
                                    </span>
                                    <h1 class="title is-3 has-text-white">Link No Longer Available</h1>
                                    <p class="subtitle is-5 has-text-grey-light">
                                        This shortened link has been removed by its owner.
                                    </p>
                                    <hr style="background-color: rgba(255,255,255,0.2);">
                                    <a href="/" class="button is-primary is-medium">
                                        <span class="icon"><i class="fas fa-home"></i></span>
                                        <span>Go to TX.WTF</span>
                                    </a>
                                </div>
                            </div>
                        </div>
                    </section>
                </body>
                </html>
                """
                return HTMLResponse(content=html_content, status_code=410)

            # Get user info from token if available
            user_id = None
            auth_header = request.headers.get("Authorization")
            if auth_header and auth_header.startswith("Bearer "):
                try:
                    import jwt

                    token = auth_header[7:]
                    payload = jwt.decode(token, jwt_secret, algorithms=[jwt_algorithm])
                    user_id = payload.get("user_id")
                except Exception:
                    pass

            # Get geographic info. The client's address, not the socket peer:
            # behind nginx the peer is the proxy (see remote_addr).
            client_addr = remote_addr(request)
            country_code = None
            if client_addr:
                try:
                    geo = lookup_ip(client_addr)
                    if geo:
                        country_code = geo.country_code
                except Exception:
                    pass

            # Record the click
            await link_service.record_click(
                session=session,
                shortened_url=shortened,
                user_id=user_id,
                referrer=request.headers.get("Referer"),
                user_agent=request.headers.get("User-Agent"),
                remote_addr=client_addr,
                country_code=country_code,
            )
            await session.commit()

            # Redirect to original URL
            return RedirectResponse(url=shortened.original_url, status_code=302)

    # **** API entry points ****

    app.include_router(
        get_user_router(engine, jwt_secret, jwt_algorithm),
        prefix="/user",
    )

    app.include_router(
        get_group_router(engine, jwt_secret, jwt_algorithm),
        prefix="/group",
    )

    app.include_router(
        get_permissions_router(engine, jwt_secret, jwt_algorithm),
        prefix="/perms",
    )

    app.include_router(
        get_bank_router(engine, jwt_secret, jwt_algorithm),
        prefix="/bank",
    )

    app.include_router(
        get_market_router(engine, jwt_secret, jwt_algorithm),
        prefix="/market",
    )

    app.include_router(
        get_loan_router(engine, jwt_secret, jwt_algorithm),
        prefix="/loan",
    )

    app.include_router(
        get_auth_router(engine, jwt_secret, jwt_algorithm),
        prefix="/auth",
    )

    app.include_router(
        get_site_router(engine, jwt_secret, jwt_algorithm),
        prefix="/site",
    )

    app.include_router(
        get_logs_router(engine, jwt_secret, jwt_algorithm),
        prefix="/logs",
    )

    app.include_router(
        get_stats_router(engine, jwt_secret, jwt_algorithm),
        prefix="/stats",
    )

    app.include_router(
        get_retention_router(engine, jwt_secret, jwt_algorithm),
        prefix="/retention",
    )

    app.include_router(
        get_wallet_router(engine, jwt_secret, jwt_algorithm),
        prefix="/wallet",
    )

    # Invite code management
    app.include_router(
        get_invite_router(engine, jwt_secret, jwt_algorithm),
        prefix="/invite",
    )

    # Email settings, verification, and notification email job
    app.include_router(
        get_email_router(engine, jwt_secret, jwt_algorithm),
        prefix="/email",
    )

    # Mail-in-a-Box admin/provisioning router
    from txwtf.api.admin_mail import get_admin_mail_router

    app.include_router(
        get_admin_mail_router(engine, jwt_secret, jwt_algorithm),
        prefix="/admin/mail",
    )

    # Billing / scrip / quota-contract routers
    from txwtf.api.billing import get_billing_router
    from txwtf.api.admin_billing import get_admin_billing_router

    app.include_router(
        get_billing_router(engine, jwt_secret, jwt_algorithm),
        prefix="/billing",
    )
    app.include_router(
        get_admin_billing_router(engine, jwt_secret, jwt_algorithm),
        prefix="/admin/billing",
    )

    # Account monetization & revenue sharing router (POST_TYPES feature 16).
    # Paths are absolute (/admin/monetization/... and /social/monetization/...).
    from txwtf.api.monetization import get_monetization_router

    app.include_router(
        get_monetization_router(engine, jwt_secret, jwt_algorithm),
    )

    # Square webhook endpoint (public, HMAC-verified)
    from txwtf.api.square_webhook import register_square_webhook

    register_square_webhook(app, engine)

    # Webmail HTTP API (caller's own mailbox: list/send/etc.)
    from txwtf.api.mailbox import get_mailbox_router

    app.include_router(
        get_mailbox_router(engine, jwt_secret, jwt_algorithm),
        prefix="/mail",
    )

    # Mailbox marketplace HTTP API (scrip-priced listings + bids).
    from txwtf.api.marketplace import get_marketplace_router

    app.include_router(
        get_marketplace_router(engine, jwt_secret, jwt_algorithm),
        prefix="/mail",
    )

    # Stream router for user-created event streams
    from txwtf.api.streams import get_stream_router

    app.include_router(
        get_stream_router(engine, jwt_secret, jwt_algorithm),
    )

    # Unified user-facing search (local categories + federated fan-out)
    from txwtf.api.search import get_search_router

    app.include_router(
        get_search_router(engine, jwt_secret, jwt_algorithm),
        prefix="/search",
    )

    # Federation discovery & key endpoints (.well-known/txwtf, webfinger, keys)
    from txwtf.api.federation import get_federation_router

    app.include_router(
        get_federation_router(engine, jwt_secret, jwt_algorithm),
    )

    # OIDC identity-provider discovery (.well-known/openid-configuration, jwks.json)
    from txwtf.api.oidc import get_oidc_router, get_oidc_flow_router

    app.include_router(
        get_oidc_router(engine, jwt_secret, jwt_algorithm),
    )

    # OIDC authorization-code flow (/oauth/authorize, /oauth/token, /oauth/userinfo)
    app.include_router(
        get_oidc_flow_router(engine, jwt_secret, jwt_algorithm),
    )

    # Federation web-of-trust admin (peers, trust, probes, settings)
    from txwtf.api.admin_federation import get_admin_federation_router

    app.include_router(
        get_admin_federation_router(engine, jwt_secret, jwt_algorithm),
        prefix="/admin/federation",
    )

    # Federated-authentication administration (providers, group policy,
    # brokered identities). Mounted under the federation admin prefix.
    from txwtf.api.admin_fed_auth import get_admin_fed_auth_router

    app.include_router(
        get_admin_fed_auth_router(engine, jwt_secret, jwt_algorithm),
        prefix="/admin/federation/auth",
    )

    # OIDC relying-party client administration. Registration was CLI-only,
    # which made onboarding an RP require shell access to the database host.
    from txwtf.api.admin_oidc import get_admin_oidc_router

    app.include_router(
        get_admin_oidc_router(engine, jwt_secret, jwt_algorithm),
        prefix="/admin/oidc",
    )

    # A user's own OIDC grants. Persisted consent is what makes prompt=none
    # work, but it also means a grant made once keeps working until withdrawn,
    # so users need somewhere to see and revoke them.
    from txwtf.api.user_oidc import get_user_oidc_router

    app.include_router(
        get_user_oidc_router(engine, jwt_secret, jwt_algorithm),
        prefix="/user/oidc",
    )

    # Dynamic client registration (RFC 7591). Refuses everything unless an
    # initial access token is configured; see txwtf.api.oidc_registration.
    from txwtf.api.oidc_registration import get_oidc_registration_router

    app.include_router(get_oidc_registration_router(engine))

    # Federated authentication: the peer-facing bootstrap + back-channel logout
    # surfaces and the SPA's instance chooser. Mounted with no prefix so the
    # /federation/auth/* paths sit beside the rest of federation discovery.
    # See docs/roadmap/FEDERATED_AUTH.md.
    from txwtf.api.fed_auth import get_fed_auth_router

    app.include_router(
        get_fed_auth_router(engine, jwt_secret, jwt_algorithm),
    )

    # Guest sign-in by device key, a hub's guests, and merging a guest into
    # an account. See docs/roadmap/CALLS_AND_GUESTS.md (C1a).
    from txwtf.api.guests import get_guest_router

    app.include_router(
        get_guest_router(engine, jwt_secret, jwt_algorithm),
        prefix="/guest",
    )

    # Each user's call and DM rules (CALLS_AND_GUESTS.md section 4).
    from txwtf.api.call_policy import get_call_policy_router

    app.include_router(
        get_call_policy_router(engine, jwt_secret, jwt_algorithm),
        prefix="/calls",
    )

    # The calls and guest settings (CALLS_AND_GUESTS.md, C1d).
    from txwtf.api.admin_calls import get_admin_calls_router

    app.include_router(get_admin_calls_router(engine, jwt_secret, jwt_algorithm))

    # FreeIPA, machines and SSH keys (docs/roadmap/FREEIPA_INTEGRATION.md).
    from txwtf.api.freeipa import get_freeipa_router

    app.include_router(get_freeipa_router(engine, jwt_secret, jwt_algorithm))

    # The settings tree (LC2), for admins: GET /settings/tree?prefix=
    from txwtf.api.settings_tree import get_settings_tree_router

    app.include_router(get_settings_tree_router(engine, jwt_secret, jwt_algorithm))

    # Calls: the call-signing public keys (CALLS_AND_GUESTS.md, C1e).
    from txwtf.api.calls import get_calls_router

    app.include_router(
        get_calls_router(engine, jwt_secret, jwt_algorithm),
        prefix="/calls",
    )

    # End-to-end-encryption key directory (X3DH prekeys + wrapped-key backup)
    from txwtf.api.e2ee import get_e2ee_router

    app.include_router(
        get_e2ee_router(engine, jwt_secret, jwt_algorithm),
    )

    # Encrypted media store (envelope-encrypted media + per-recipient key grants)
    from txwtf.api.media_store import get_media_store_router

    app.include_router(
        get_media_store_router(engine, jwt_secret, jwt_algorithm),
    )

    # Content retention policy (local public + per-peer federated + user private)
    from txwtf.api.content_retention import get_content_retention_router

    app.include_router(
        get_content_retention_router(engine, jwt_secret, jwt_algorithm),
    )

    # Country deny/allow policy (TRAFFIC_ANALYTICS.md, section 7). The
    # middleware is registered with the others above.
    from txwtf.api.country_policy import get_country_policy_router

    app.include_router(
        get_country_policy_router(engine, jwt_secret, jwt_algorithm),
    )

    # Traffic analytics admin API (TRAFFIC_ANALYTICS.md, section 4).
    from txwtf.api.traffic import get_traffic_router

    app.include_router(
        get_traffic_router(engine, jwt_secret, jwt_algorithm),
    )

    # Public traffic figures (TRAFFIC_ANALYTICS.md, section 8).
    from txwtf.api.public_stats import get_public_stats_router

    app.include_router(
        get_public_stats_router(engine, jwt_secret, jwt_algorithm),
    )

    # Per-account bot memory (durable, queryable, audience-scoped)
    from txwtf.api.memory import get_memory_router

    app.include_router(
        get_memory_router(engine, jwt_secret, jwt_algorithm),
    )

    # Notification router for user notifications
    from txwtf.api.notification import get_notification_router

    app.include_router(
        get_notification_router(engine, jwt_secret, jwt_algorithm),
    )

    # Social media router for posts, follows, DMs
    from txwtf.api.social import create_social_router

    app.include_router(
        create_social_router(engine, jwt_secret, jwt_algorithm),
    )

    # WebSocket router for real-time events
    from txwtf.api.websocket import WS_SESSION_CHECK_SECONDS, get_websocket_router

    app.include_router(
        get_websocket_router(
            engine,
            jwt_secret,
            jwt_algorithm,
            session_check_interval=config(
                "TXWTF_WS_SESSION_CHECK_SECONDS",
                default=WS_SESSION_CHECK_SECONDS,
                cast=float,
            ),
        ),
    )

    # Registry router for hierarchical key-value storage
    from txwtf.api.registry import get_registry_router, get_registry_subrouter

    _registry_redis_url = redis_url or config(
        "TXWTF_REDIS_URL", default="redis://localhost:6379/0"
    )
    # Include subrouter first (more specific routes)
    app.include_router(
        get_registry_subrouter(engine, jwt_secret, jwt_algorithm, _registry_redis_url),
    )
    app.include_router(
        get_registry_router(engine, jwt_secret, jwt_algorithm, _registry_redis_url),
    )

    # **** Web frontend and the backend pages' assets ****
    # /static layers txwtf/assets (the backend pages' own files, whose URLs
    # must not break) over the SPA's web directory, TXWTF_WEB_DIR. /app serves
    # the SPA's index.html, or a 404 note when no SPA is installed. See
    # txwtf/api/web.py and docs/FRONTEND.md.
    from txwtf.api.web import (
        ASSETS_DIR,
        NO_SPA_NOTE,
        LayeredStaticFiles,
        resolve_web_dir,
    )

    web_root = resolve_web_dir(web_dir)
    app.state.web_dir = web_root
    _index_path = web_root / "index.html"
    _config_path = web_root / "config.json"

    @app.get("/static/config.json", tags=["frontend"], include_in_schema=False)
    async def serve_spa_config():
        """The SPA's runtime config, or ``{}`` (same origin) when it has none."""
        if _config_path.is_file():
            return FileResponse(_config_path, media_type="application/json")
        return JSONResponse({})

    app.mount("/static", LayeredStaticFiles([ASSETS_DIR, web_root]), name="static")

    async def _rendered_index():
        """Serve index.html with the site's real title + logos baked in.

        index.html ships hardcoded ``TX.WTF`` text and default logos; the
        frontend later overwrites them from ``/social/site-info``, which
        produces a visible flash of the default branding on first paint.
        Inject the configured values server-side so the very first byte of
        HTML already carries the right branding (no flash). Falls back to
        the raw file on any error.
        """
        import html as _html
        import re as _re

        from fastapi.responses import HTMLResponse

        if not _index_path.is_file():
            return HTMLResponse(NO_SPA_NOTE, status_code=404)
        text = _index_path.read_text(encoding="utf-8")
        try:
            async with get_session(engine, user_id=0) as session:
                title = await txwtf.core.get_site_title(session)
                logo = await txwtf.core.get_site_logo(session)
                logo_small = await txwtf.core.get_site_logo_small(session)
                logo_file_id = await txwtf.core.get_site_logo_file_id(session)
                logo_small_file_id = await txwtf.core.get_site_logo_small_file_id(
                    session
                )
                login_logo, navbar_logo = logo, logo_small
                if logo_file_id is not None or logo_small_file_id is not None:
                    from txwtf.core.model import UserFile
                    from txwtf.core.storage import get_storage_backend

                    storage = get_storage_backend()

                    async def _file_url(fid):
                        if fid is None:
                            return None
                        stmt = select(UserFile).where(
                            UserFile.id == fid,
                            UserFile.deleted == False,
                        )
                        uf = (await session.exec(stmt)).first()
                        return await storage.get_url(uf.storage_key) if uf else None

                    login_logo = (await _file_url(logo_file_id)) or logo
                    navbar_logo = (await _file_url(logo_small_file_id)) or logo_small
        except Exception:
            return HTMLResponse(text)

        safe_title = _html.escape(str(title or "").strip() or "tx.wtf")

        def _sub(pattern, repl):
            nonlocal text
            text = _re.sub(pattern, repl, text, count=1, flags=_re.S)

        _sub(r"<title>.*?</title>", lambda m: f"<title>{safe_title}</title>")
        _sub(
            r'(<span id="navbar-site-title"[^>]*>).*?(</span>)',
            lambda m: m.group(1) + safe_title + m.group(2),
        )
        _sub(
            r'(<h1 id="login-site-title"[^>]*>).*?(</h1>)',
            lambda m: m.group(1) + safe_title + m.group(2),
        )
        if navbar_logo:
            nl = _html.escape(str(navbar_logo), quote=True)
            _sub(
                r'(<img id="navbar-logo"[^>]*\bsrc=")[^"]*(")',
                lambda m: m.group(1) + nl + m.group(2),
            )
        if login_logo:
            ll = _html.escape(str(login_logo), quote=True)
            _sub(
                r'(<img id="login-logo"[^>]*\bsrc=")[^"]*(")',
                lambda m: m.group(1) + ll + m.group(2),
            )
        return HTMLResponse(text)

    @app.get("/app", tags=["frontend"])
    async def serve_frontend():
        """Serve the web frontend application."""
        return await _rendered_index()

    # User-Agent substrings used by link-unfurling crawlers (Slack,
    # Facebook, Twitter, LinkedIn, Discord, Telegram, WhatsApp, etc.).
    # These bots fetch a URL to extract OpenGraph metadata; the SPA
    # shell has none, so for post deep-links we redirect them to the
    # server-rendered /social/p/{id} permalink which carries og:* tags.
    _SOCIAL_CRAWLER_UAS = (
        "slackbot",
        "facebookexternalhit",
        "facebot",
        "twitterbot",
        "linkedinbot",
        "discordbot",
        "telegrambot",
        "whatsapp",
        "skypeuripreview",
        "pinterest",
        "redditbot",
        "embedly",
        "iframely",
        "vkshare",
        "tumblr",
        "bitlybot",
        "mastodon",
    )

    @app.get("/app/{path:path}", tags=["frontend"])
    async def serve_frontend_spa(path: str, request: Request):
        """Serve the SPA for all /app/* sub-paths.

        This catch-all route enables client-side routing — the browser
        can navigate to /app/post/42, /app/market/BTC-USD, etc. and
        the SPA's JavaScript router will parse the URL and show the
        correct screen.  Without this, refreshing or directly visiting
        a deep-link URL would return a 404.

        For post deep-links (``/app/post/{id}``) requested by a known
        link-unfurling crawler, redirect to ``/social/p/{id}`` which
        renders OpenGraph/Twitter Card meta tags so Slack, Facebook,
        etc. produce a rich preview instead of a blank unfurl.
        """
        import re

        from fastapi.responses import RedirectResponse

        ua = (request.headers.get("user-agent") or "").lower()
        if ua and any(bot in ua for bot in _SOCIAL_CRAWLER_UAS):
            m = re.match(r"^post/(\d+)/?$", path)
            if m:
                return RedirectResponse(url=f"/social/p/{m.group(1)}", status_code=302)
        return await _rendered_index()

    # **** Favicon endpoint based on site logo ****
    @app.get("/favicon.ico", tags=["frontend"])
    async def serve_favicon():
        """Serve favicon based on site logo setting or default."""
        from fastapi.responses import Response
        from txwtf.core.db import get_session
        from txwtf.core.model import UserFile
        from txwtf.core.storage import get_storage_backend

        try:
            # Reads fixed site settings, like /social/site-info.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                # Try to get site logo small file ID first, then regular logo
                file_id = await txwtf.core.get_site_logo_small_file_id(session)
                if file_id is None:
                    file_id = await txwtf.core.get_site_logo_file_id(session)

                if file_id is not None:
                    # Get the file from database
                    stmt = select(UserFile).where(
                        UserFile.id == file_id,
                        UserFile.deleted == False,
                    )
                    result = await session.exec(stmt)
                    user_file = result.first()

                    if user_file is not None:
                        try:
                            # Retrieve file content from storage
                            storage = get_storage_backend()
                            content = await storage.retrieve(user_file.storage_key)

                            # Determine content type - prefer ICO but accept others
                            content_type = user_file.mime_type or "image/x-icon"

                            return Response(
                                content=content,
                                media_type=content_type,
                                headers={
                                    "Cache-Control": "public, max-age=86400",  # Cache for 1 day
                                },
                            )
                        except Exception as e:
                            logging.getLogger(__name__).warning(
                                f"Failed to retrieve favicon from storage: {e}"
                            )
        except Exception as e:
            logging.getLogger(__name__).warning(
                f"Failed to get favicon from settings: {e}"
            )

        # Fall back to default favicon from static files
        default_favicon = ASSETS_DIR / "img" / "cropped-atxcf_logo_small-32x32.jpg"
        if default_favicon.exists():
            return FileResponse(
                default_favicon,
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=86400"},
            )

        # If no favicon available, return 404
        raise HTTPException(status_code=404, detail="No favicon available")

    @app.get("/apple-touch-icon.png", tags=["frontend"])
    @app.get("/apple-touch-icon-precomposed.png", tags=["frontend"])
    async def serve_apple_touch_icon():
        """Serve Apple Touch Icon based on site logo setting or default."""
        from fastapi.responses import Response
        from txwtf.core.db import get_session
        from txwtf.core.model import UserFile
        from txwtf.core.storage import get_storage_backend

        try:
            # Reads fixed site settings, like /social/site-info.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                # Try to get regular site logo (larger version) for touch icon
                file_id = await txwtf.core.get_site_logo_file_id(session)
                if file_id is None:
                    file_id = await txwtf.core.get_site_logo_small_file_id(session)

                if file_id is not None:
                    stmt = select(UserFile).where(
                        UserFile.id == file_id,
                        UserFile.deleted == False,
                    )
                    result = await session.exec(stmt)
                    user_file = result.first()

                    if user_file is not None:
                        try:
                            storage = get_storage_backend()
                            content = await storage.retrieve(user_file.storage_key)

                            content_type = user_file.mime_type or "image/png"

                            return Response(
                                content=content,
                                media_type=content_type,
                                headers={
                                    "Cache-Control": "public, max-age=86400",
                                },
                            )
                        except Exception as e:
                            logging.getLogger(__name__).warning(
                                f"Failed to retrieve touch icon from storage: {e}"
                            )
        except Exception as e:
            logging.getLogger(__name__).warning(
                f"Failed to get touch icon from settings: {e}"
            )

        # Fall back to default logo from static files
        default_icon = ASSETS_DIR / "img" / "atxcf_logo_small.jpg"
        if default_icon.exists():
            return FileResponse(
                default_icon,
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=86400"},
            )

        raise HTTPException(status_code=404, detail="No touch icon available")

    # **** Static files for uploads ****
    # Uploads are untrusted user content. They are served through
    # ``SecureUploadStaticFiles`` (not plain ``StaticFiles``) which forces
    # Content-Disposition: attachment, X-Content-Type-Options: nosniff and a
    # locked-down Content-Security-Policy on every response, so .html/.svg and
    # friends can never execute inline on the app origin (stored-XSS).
    # Private files are served only with a signed URL; see
    # SecureUploadStaticFiles and txwtf.core.upload_access.
    uploads_dir = Path(config("TXWTF_STORAGE_PATH", default="/tmp/txwtf-uploads"))
    uploads_url = config("TXWTF_STORAGE_URL", default="/uploads")
    if not uploads_dir.exists():
        # Create the uploads directory if it doesn't exist
        uploads_dir.mkdir(parents=True, exist_ok=True)
    app.mount(
        uploads_url,
        SecureUploadStaticFiles(directory=str(uploads_dir), engine=engine),
        name="uploads",
    )

    return app


def launch(host: str = "0.0.0.0", port: int = 8086, **kwargs):
    """
    Launch the txwtf.api backend using uvicorn with optional CORS origins.

    Args:
        host (str): The host address to bind the server to (default: "0.0.0.0").
        port (int): The port number to run the server on (default: 8086).
    """
    # Do not force a wildcard origin here. Leaving ``origins`` unset lets
    # ``create_app`` apply its safe localhost dev default; an explicit
    # allowlist can still be passed via kwargs for production.
    if "origins" in kwargs and kwargs["origins"] is None:
        del kwargs["origins"]
    app_factory = lambda: create_app(**kwargs)
    uvicorn.run(app_factory, host=host, port=port, factory=True)
