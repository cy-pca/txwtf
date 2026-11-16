"""TX.WTF Webmail HTTP API.

FastAPI router (mounted at ``/mail``) that lets an authenticated user
read, send, and manage their own mailbox(es). Heavy lifting happens in
:mod:`txwtf.core.mailbox`.

Implements **Item 4** of ``docs/roadmap/MIAB_WEBMAIL_PLAN.md``.
"""

import hashlib
import logging
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    File,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.mail_crypto import decrypt_password, encrypt_password
from txwtf.core.mailbox import (
    MailboxClient,
    MailboxConnectionPool,
    MailboxError,
    MailboxNotProvisioned,
    OutgoingMessage,
)
from txwtf.core.mailinabox import (
    MailInABoxClient,
    MiaBError,
    get_miab_config_from_settings,
    save_miab_config_to_settings,
)
from txwtf.core.model import EmailAddress, EmailAddressType, MailboxStatus, UserFile
from txwtf.core.storage import get_storage_backend
from txwtf.core.mailbox_notify import (
    notify_mailbox_deleted,
    notify_mailbox_exported,
    notify_mailbox_password_rotated,
    notify_mailbox_reset,
    notify_mailbox_restored,
)

logger = logging.getLogger(__name__)


def _reject_header_newlines(value: Optional[str], field_name: str) -> Optional[str]:
    """Reject CR/LF (and NUL) in a value destined for an email header.

    ``Subject``, ``In-Reply-To`` and ``References`` are attacker-controlled and
    written straight into message headers. An embedded ``\\r`` or ``\\n`` would
    let a caller inject additional headers or a body (SMTP/MIME header
    injection), so any control character that could break header framing is a
    hard 400 rather than being silently stripped.
    """
    if value is None:
        return None
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} must not contain newline or control characters",
        )
    return value


# ============================================================================
# Pydantic models
# ============================================================================


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    domain: str
    address_type: str
    quota_mb: int
    quota_used_bytes: int
    status: str
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class AccountListResponse(BaseModel):
    accounts: List[AccountOut]


class DomainsResponse(BaseModel):
    domains: List[str]


class AccountCreateRequest(BaseModel):
    email: EmailStr
    quota_mb: Optional[int] = Field(default=None, ge=0)


class AccountCreateResponse(BaseModel):
    account: AccountOut
    generated_password: str


class RotatePasswordResponse(BaseModel):
    account: AccountOut
    generated_password: str


class ResetMailboxResponse(BaseModel):
    account: AccountOut
    deleted_per_folder: Dict[str, int]
    total_deleted: int


class FolderOut(BaseModel):
    name: str
    flags: List[str]
    delimiter: str


class FolderListResponse(BaseModel):
    folders: List[FolderOut]


class MessageHeaderOut(BaseModel):
    uid: int
    flags: List[str]
    from_: str = Field(alias="from")
    to: str
    cc: str
    subject: str
    date: str
    size: int

    model_config = ConfigDict(populate_by_name=True)


class MessageListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    messages: List[MessageHeaderOut]


class MessagePartOut(BaseModel):
    content_type: str
    filename: Optional[str]
    content_id: Optional[str]
    size: int
    is_attachment: bool


class MessageOut(BaseModel):
    uid: int
    flags: List[str]
    headers: Dict[str, str]
    text_body: Optional[str]
    html_body: Optional[str]
    parts: List[MessagePartOut]
    raw_size: int


class FlagsRequest(BaseModel):
    seen: Optional[bool] = None


class MoveRequest(BaseModel):
    destination: str


class AttachmentIn(BaseModel):
    """One attachment for an outgoing message. ``data_base64`` is the
    standard-base64 (RFC 4648) encoding of the file's bytes. The
    total decoded payload across all attachments is capped at
    ``MAX_ATTACHMENT_TOTAL_BYTES`` (25 MB) to match common provider
    limits.
    """

    filename: str
    content_type: str = "application/octet-stream"
    data_base64: str


# Total decoded attachment size cap per message (25 MB). MiaB / Postfix
# defaults match this; raise if your transport supports more.
MAX_ATTACHMENT_TOTAL_BYTES = 25 * 1024 * 1024


class SendRequest(BaseModel):
    to: List[EmailStr]
    subject: str
    body_text: Optional[str] = None
    body_html: Optional[str] = None
    cc: List[EmailStr] = Field(default_factory=list)
    bcc: List[EmailStr] = Field(default_factory=list)
    reply_to: Optional[EmailStr] = None
    in_reply_to: Optional[str] = None
    references: Optional[str] = None
    attachments: List[AttachmentIn] = Field(default_factory=list)
    # IDs of pre-existing ``UserFile`` rows owned by (or shared with)
    # the caller. The server hydrates each into an attachment by
    # streaming the bytes out of the storage backend. The combined
    # decoded size of ``attachments`` + ``existing_file_ids`` is
    # subject to the same ``MAX_ATTACHMENT_TOTAL_BYTES`` cap.
    existing_file_ids: List[int] = Field(default_factory=list)


class SendResponse(BaseModel):
    message_id: str


class SaveAttachmentRequest(BaseModel):
    """Request body for saving an inbound mail attachment into the
    caller's UserFile set (the same set posts/DMs draw from)."""

    description: Optional[str] = Field(default=None, max_length=1024)
    alt_text: Optional[str] = Field(default=None, max_length=512)


class SaveAttachmentResponse(BaseModel):
    """Mirror of ``FileUploadResponse`` for symmetry with the
    ``/social/files`` upload endpoint."""

    id: int
    original_name: str
    mime_type: str
    file_size: int
    url: Optional[str] = None


# --- Self-service alias / quota / pricing ---------------------------------


class MailPricingResponse(BaseModel):
    """SCRIP cost of one-time mail self-service operations."""

    alias_create_scrip: str
    quota_upgrade_per_gb_scrip: str
    mailbox_daily_scrip: Optional[str] = None
    mailbox_pricing_domain: Optional[str] = None


class MailDomainsResponse(BaseModel):
    """List of mail domains the platform allows new mailboxes on."""

    domains: List[str]
    default_domain: Optional[str] = None


class CreateAliasRequest(BaseModel):
    address: EmailStr
    forwards_to: List[EmailStr] = Field(default_factory=list)
    permitted_senders: Optional[List[EmailStr]] = None


class AliasOut(BaseModel):
    id: int
    address: str
    forwards_to: List[str]
    permitted_senders: Optional[List[str]] = None
    parent_address_id: Optional[int] = None
    scrip_charged: Optional[str] = None


class AliasListResponse(BaseModel):
    aliases: List[AliasOut]


class QuotaUpgradeRequest(BaseModel):
    additional_gb: int = Field(ge=1, le=1024)


class QuotaUpgradeResponse(BaseModel):
    account: AccountOut
    scrip_charged: str


class SocialContactOut(BaseModel):
    """A user from the caller's social graph offered for recipient autocomplete."""

    user_id: int
    username: str
    email: str
    name: str
    source: str  # "followers" | "following" | "mutual"


class SocialContactListResponse(BaseModel):
    contacts: List[SocialContactOut]


# ============================================================================
# Helpers
# ============================================================================


def _account_to_out(addr: EmailAddress) -> AccountOut:
    return AccountOut(
        id=addr.id,
        email=addr.email,
        domain=addr.domain,
        address_type=(
            addr.address_type.value
            if hasattr(addr.address_type, "value")
            else str(addr.address_type)
        ),
        quota_mb=addr.quota_mb,
        quota_used_bytes=addr.quota_used_bytes,
        status=(
            addr.status.value if hasattr(addr.status, "value") else str(addr.status)
        ),
        created_at=addr.created_at,
        updated_at=addr.updated_at,
    )


def _miab_hostname(api_url: str) -> str:
    """Extract the bare hostname from a MiaB ``api_url`` like
    ``https://mx.example.com/`` -> ``mx.example.com``.
    """
    if not api_url:
        return ""
    parsed = urlparse(api_url)
    return parsed.hostname or api_url


def _split_mbox(data: bytes) -> List[bytes]:
    """Parse mbox bytes into individual RFC822 messages.

    Splits on lines starting with ``From `` (the standard mbox-O
    separator). Reverses the ``>From``-quoting that ``export_my_account``
    applies. Returns the list of per-message byte blobs (newline-
    normalized).
    """
    if not data:
        return []
    text = data.replace(b"\r\n", b"\n")
    lines = text.split(b"\n")
    messages: List[bytes] = []
    current: List[bytes] = []
    in_msg = False
    for line in lines:
        if line.startswith(b"From "):
            if in_msg and current:
                messages.append(b"\n".join(current).strip(b"\n"))
            current = []
            in_msg = True
            continue
        if in_msg:
            # Unescape >From at line start
            if line.startswith(b">From "):
                line = line[1:]
            current.append(line)
    if in_msg and current:
        messages.append(b"\n".join(current).strip(b"\n"))
    # Filter out empty trailing entries
    return [m for m in messages if m]


async def _get_owned_account(session, user_id: int, account_id: int) -> EmailAddress:
    addr = await session.get(EmailAddress, account_id)
    if addr is None:
        raise HTTPException(404, "Mailbox not found")
    if addr.owner_user_id != user_id:
        raise HTTPException(403, "Mailbox does not belong to caller")
    if addr.status == MailboxStatus.DELETED:
        raise HTTPException(410, "Mailbox is deleted")
    if addr.status == MailboxStatus.SUSPENDED:
        raise HTTPException(
            402,
            "Mailbox is suspended due to unpaid scrip; "
            "top up your scrip balance to restore access.",
        )
    return addr


async def _get_social_contacts(
    session,
    caller_id: int,
    q: str = "",
    limit: int = 20,
) -> List[SocialContactOut]:
    """Build the social-graph recipient-autocomplete list for ``caller_id``.

    Pulls users the caller follows and is followed by, joins to ``User`` to
    pick up name + email, optionally filters by a case-insensitive substring
    across username / name / email, and tags each row with a ``source`` of
    ``mutual`` / ``following`` / ``followers``. Results are sorted
    mutual-first then alphabetically by username.

    Split out of the route handler so it can be unit-tested directly.
    """
    from txwtf.core.model import Follow, User

    following_rows = (
        (
            await session.execute(
                select(Follow.following_id)
                .where(Follow.follower_id == caller_id)
                .limit(500)
            )
        )
        .scalars()
        .all()
    )
    follower_rows = (
        (
            await session.execute(
                select(Follow.follower_id)
                .where(Follow.following_id == caller_id)
                .limit(500)
            )
        )
        .scalars()
        .all()
    )

    following_set = {int(i) for i in following_rows}
    follower_set = {int(i) for i in follower_rows}
    candidate_ids = following_set | follower_set
    if not candidate_ids:
        return []

    user_stmt = select(User).where(User.id.in_(candidate_ids))
    ql = (q or "").strip().lower()
    if ql:
        like = f"%{ql}%"
        user_stmt = user_stmt.where(
            (User.username.ilike(like))
            | (User.email.ilike(like))
            | (User.name.ilike(like))
        )
    user_stmt = user_stmt.order_by(User.username).limit(limit)
    users = (await session.execute(user_stmt)).scalars().all()

    rank = {"mutual": 0, "following": 1, "followers": 2}
    contacts: List[SocialContactOut] = []
    for u in users:
        in_following = u.id in following_set
        in_followers = u.id in follower_set
        if in_following and in_followers:
            source = "mutual"
        elif in_following:
            source = "following"
        else:
            source = "followers"
        contacts.append(
            SocialContactOut(
                user_id=int(u.id),
                username=u.username,
                email=str(u.email),
                name=u.name or "",
                source=source,
            )
        )
    contacts.sort(key=lambda c: (rank.get(c.source, 99), c.username.lower()))
    return contacts


async def _open_client(
    session, addr: EmailAddress, miab_hostname: str
) -> MailboxClient:
    """Decrypt the credential and return a connected ``MailboxClient``."""
    if not addr.miab_password_enc:
        raise MailboxNotProvisioned(f"EmailAddress {addr.id} has no stored credential")
    plain = await decrypt_password(session, addr.miab_password_enc)
    if not plain:
        raise MailboxNotProvisioned(
            f"Failed to decrypt credential for EmailAddress {addr.id}"
        )
    return MailboxClient(
        address=addr.email,
        password=plain,
        server=miab_hostname,
    )


# ============================================================================
# Router
# ============================================================================


def get_mailbox_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
    pool: Optional[MailboxConnectionPool] = None,
) -> APIRouter:
    """Webmail HTTP API. Mount at ``/mail``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["mail"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not Found"},
        },
    )

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    _pool = pool or MailboxConnectionPool()

    # ------------------------------------------------------------------
    # Account management (caller's own mailboxes)
    # ------------------------------------------------------------------

    # NOTE: the user-facing GET /domains endpoint is defined further down
    # (``get_mail_domains``) and serves the cached ``miab/managed_domains``
    # setting. A previous endpoint here issued a live MiaB admin call,
    # which required ``SettingRead`` on the credential settings — ordinary
    # mailbox creators don't have that, so it returned 401 and broke the
    # "Add Email Address" dialog.

    @router.get("/accounts", response_model=AccountListResponse)
    async def list_my_accounts(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AccountListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountListOwn],
            ) as session:
                stmt = (
                    select(EmailAddress)
                    .where(EmailAddress.owner_user_id == token_payload["user_id"])
                    .where(EmailAddress.status != MailboxStatus.DELETED)
                    .order_by(EmailAddress.email)
                )
                rows = (await session.execute(stmt)).scalars().all()
                return AccountListResponse(accounts=[_account_to_out(r) for r in rows])

    @router.get(
        "/contacts/social",
        response_model=SocialContactListResponse,
        summary="Recipient autocomplete source from the caller's social graph",
    )
    async def list_social_contacts(
        request: Request,
        q: str = Query(
            default="",
            max_length=128,
            description="Substring filter (username/name/email, case-insensitive)",
        ),
        limit: int = Query(default=20, ge=1, le=50),
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SocialContactListResponse:
        """Return users the caller follows and/or is followed by, optionally
        filtered by a substring across username, display name, and email.

        Used as an additional recipient-autocomplete source in the webmail
        compose UI (alongside recent senders and the global user directory).
        Results are tagged ``source`` ∈ ``{"followers", "following", "mutual"}``
        so the UI can prioritise mutual followers.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageSend],
            ) as session:
                contacts = await _get_social_contacts(
                    session,
                    caller_id=token_payload["user_id"],
                    q=q,
                    limit=limit,
                )
                return SocialContactListResponse(contacts=contacts)

    @router.post("/accounts", response_model=AccountCreateResponse)
    async def create_my_account(
        request: Request,
        body: AccountCreateRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AccountCreateResponse:
        # Note: rate limiting per user is enforced by the global rate
        # limiter on the FastAPI app; per the plan, additional account
        # creation is rate-limited but not free.
        from txwtf.api.admin_mail import _provision_account

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountCreateOwn],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")
                addr, plaintext = await _provision_account(
                    session,
                    cfg,
                    email=body.email.lower(),
                    owner_user_id=token_payload["user_id"],
                    password=None,  # always auto-generate for self-service
                    quota_mb=body.quota_mb,
                    address_type=EmailAddressType.ADDITIONAL.value,
                )
                # Generated password must be returned exactly once.
                if not plaintext:
                    raise HTTPException(
                        500,
                        "Account provisioned without auto-generated password",
                    )
                # Notification was already emitted by _provision_account.
                return AccountCreateResponse(
                    account=_account_to_out(addr),
                    generated_password=plaintext,
                )

    @router.delete("/accounts/{account_id}", response_model=AccountOut)
    async def delete_my_account(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
        confirm: bool = Query(
            False,
            description="Required: set to true to confirm permanent deletion. "
            "Deletion is irreversible — all messages will be lost.",
        ),
    ) -> AccountOut:
        if not confirm:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Permanent deletion: pass ?confirm=true to proceed. "
                    "All messages will be irrecoverably lost and any active "
                    "quota contract for this mailbox will be cancelled."
                ),
            )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountDeleteOwn],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                # Cancel any active QuotaContracts that fund this mailbox so
                # the user is not charged after deletion.
                from txwtf.core.model import (
                    ContractStatus as _ContractStatus,
                    QuotaContract as _QuotaContract,
                )
                from txwtf.core.billing import cancel_contract as _cancel_contract

                contract_rows = (
                    (
                        await session.execute(
                            select(_QuotaContract).where(
                                _QuotaContract.email_address_id == addr.id,
                                _QuotaContract.status != _ContractStatus.CANCELLED,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for contract in contract_rows:
                    await _cancel_contract(session, contract.id, immediate=True)

                cfg = await get_miab_config_from_settings(session)
                if cfg.configured:
                    async with MailInABoxClient(cfg) as client:
                        try:
                            await client.delete_user(addr.email)
                        except MiaBError as exc:
                            logger.warning(
                                "MiaB delete_user(%s) failed: %s",
                                addr.email,
                                exc,
                            )
                addr.status = MailboxStatus.DELETED
                addr.miab_synced = True
                addr.miab_last_sync = datetime.utcnow()
                addr.miab_sync_error = None
                session.add(addr)
                await notify_mailbox_deleted(session, addr)
                await session.commit()
                await session.refresh(addr)
                return _account_to_out(addr)

    @router.post(
        "/accounts/{account_id}/rotate-password",
        response_model=RotatePasswordResponse,
    )
    async def rotate_password(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> RotatePasswordResponse:
        from txwtf.api.admin_mail import _gen_password

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountUpdateOwn],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")
                new_pw = _gen_password()
                async with MailInABoxClient(cfg) as client:
                    try:
                        await client.set_password(addr.email, new_pw)
                    except MiaBError as exc:
                        raise HTTPException(502, f"MiaB set_password: {exc}")
                addr.miab_password_enc = await encrypt_password(session, new_pw)
                addr.miab_synced = True
                addr.miab_last_sync = datetime.utcnow()
                addr.miab_sync_error = None
                session.add(addr)
                await notify_mailbox_password_rotated(session, addr)
                await session.commit()
                await session.refresh(addr)
                return RotatePasswordResponse(
                    account=_account_to_out(addr),
                    generated_password=new_pw,
                )

    @router.post(
        "/accounts/{account_id}/reset",
        response_model=ResetMailboxResponse,
    )
    async def reset_my_account(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
        confirm: bool = Query(
            False,
            description="Required: set to true to confirm. All messages "
            "in every folder will be permanently deleted. "
            "The account itself and its quota contract are "
            "preserved.",
        ),
    ) -> ResetMailboxResponse:
        if not confirm:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Mailbox reset is irreversible: pass ?confirm=true to "
                    "proceed. All messages in every folder will be "
                    "permanently deleted; the account and its quota "
                    "contract remain intact."
                ),
            )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountResetOwn],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")
                miab_url = cfg.api_base_url or ""
                hostname = urlparse(miab_url).hostname or ""
                async with await _open_client(session, addr, hostname) as client:
                    try:
                        per_folder = await client.purge_all_messages()
                    except MailboxError as exc:
                        raise HTTPException(502, f"IMAP error: {exc}")
                addr.miab_last_sync = datetime.utcnow()
                session.add(addr)
                total = sum(per_folder.values())
                await notify_mailbox_reset(session, addr, total_deleted=total)
                await session.commit()
                await session.refresh(addr)
                return ResetMailboxResponse(
                    account=_account_to_out(addr),
                    deleted_per_folder=per_folder,
                    total_deleted=total,
                )

    # ------------------------------------------------------------------
    # Export / Restore
    # ------------------------------------------------------------------

    @router.get("/accounts/{account_id}/export")
    async def export_my_account(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ):
        """Stream a tar archive of every message in every folder.

        The archive contains one ``mbox`` file per IMAP folder, named
        after the folder (slashes replaced with underscores). Each
        message is written using standard ``From _`` mbox separator
        format with a UTC timestamp; this matches what most desktop
        mail clients expect for restore.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountExportOwn],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")
                hostname = urlparse(cfg.api_base_url or "").hostname or ""
                # Build the tar in memory while still inside the
                # session so we can update sync time and notify.
                import io
                import tarfile

                buf = io.BytesIO()
                total_messages = 0
                folder_count = 0
                async with await _open_client(session, addr, hostname) as client:
                    folders = await client.list_folders()
                    with tarfile.open(fileobj=buf, mode="w") as tar:
                        for f in folders:
                            if any(flag.lower() == "\\noselect" for flag in f.flags):
                                continue
                            try:
                                uids = await client.iter_folder_uids(f.name)
                            except MailboxError as exc:
                                raise HTTPException(502, f"IMAP error: {exc}")
                            if not uids:
                                continue
                            mbox_buf = io.BytesIO()
                            for uid in uids:
                                try:
                                    raw, _flags = await client.fetch_message_raw(
                                        f.name, uid
                                    )
                                except MailboxError:
                                    continue
                                if not raw:
                                    continue
                                # mbox From_ separator
                                ts = datetime.utcnow().strftime("%a %b %d %H:%M:%S %Y")
                                mbox_buf.write(f"From - {ts}\n".encode("utf-8"))
                                # Escape any "From " at line start
                                normalized = raw.replace(b"\r\n", b"\n")
                                escaped = b"\n".join(
                                    (b">" + ln) if ln.startswith(b"From ") else ln
                                    for ln in normalized.split(b"\n")
                                )
                                mbox_buf.write(escaped)
                                if not escaped.endswith(b"\n"):
                                    mbox_buf.write(b"\n")
                                mbox_buf.write(b"\n")
                                total_messages += 1
                            data = mbox_buf.getvalue()
                            if not data:
                                continue
                            folder_count += 1
                            safe_name = f.name.replace("/", "_") + ".mbox"
                            info = tarfile.TarInfo(name=safe_name)
                            info.size = len(data)
                            info.mtime = int(datetime.utcnow().timestamp())
                            tar.addfile(info, io.BytesIO(data))
                addr.miab_last_sync = datetime.utcnow()
                session.add(addr)
                payload = buf.getvalue()
                fname = f"{addr.email.replace('@', '_at_')}.tar"
                # Persist a copy of the archive into the user's file
                # attachment space so they can re-download later, share
                # via posts/DMs, and so it's tracked in their quota /
                # gallery views. Failures here do NOT block the export
                # download — they simply omit the user_file_id header.
                user_file_id: Optional[int] = None
                try:
                    storage = get_storage_backend()
                    stored = await storage.store(
                        file_data=payload,
                        filename=fname,
                        mime_type="application/x-tar",
                        user_id=token_payload["user_id"],
                    )
                    checksum = hashlib.sha256(payload).hexdigest()
                    user_file = UserFile(
                        user_id=token_payload["user_id"],
                        original_name=fname,
                        mime_type="application/x-tar",
                        file_size=len(payload),
                        storage_backend=stored.backend_type,
                        storage_key=stored.storage_key,
                        checksum_sha256=checksum,
                        cached_url=stored.public_url,
                        description=(
                            f"Mailbox export of {addr.email}: "
                            f"{total_messages} message(s) across "
                            f"{folder_count} folder(s)."
                        ),
                        is_private=True,
                    )
                    session.add(user_file)
                    await session.flush()
                    user_file_id = user_file.id
                except RuntimeError:
                    # Storage backend not initialized; skip silently.
                    logger.debug(
                        "Storage backend unavailable for mailbox export "
                        "of %s; skipping UserFile copy.",
                        addr.email,
                    )
                except Exception:  # pragma: no cover - defensive
                    logger.exception("Failed to save mailbox export to user files")
                await notify_mailbox_exported(
                    session,
                    addr,
                    total_messages=total_messages,
                    folders=folder_count,
                    bytes_written=len(payload),
                    user_file_id=user_file_id,
                )
                await session.commit()
                headers = {
                    "Content-Disposition": (f'attachment; filename="{fname}"'),
                    "X-Mailbox-Total-Messages": str(total_messages),
                    "X-Mailbox-Folder-Count": str(folder_count),
                }
                if user_file_id is not None:
                    headers["X-Mailbox-User-File-Id"] = str(user_file_id)
                return StreamingResponse(
                    iter([payload]),
                    media_type="application/x-tar",
                    headers=headers,
                )

    class RestoreMailboxResponse(BaseModel):
        account: AccountOut
        appended: int
        folders: int
        failed: int
        per_folder: Dict[str, int]

    @router.post(
        "/accounts/{account_id}/restore",
        response_model=RestoreMailboxResponse,
    )
    async def restore_my_account(
        account_id: int,
        request: Request,
        archive: Annotated[UploadFile, File(description="tar archive of .mbox files")],
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> "RestoreMailboxResponse":
        """Upload a tar archive (as produced by ``/export``) and APPEND
        every message into the matching folder. Folders are created if
        absent. Existing messages are NOT deduplicated; restoring twice
        produces duplicates."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountRestoreOwn],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                blob = await archive.read()
                if not blob:
                    raise HTTPException(400, "empty archive")
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")
                hostname = urlparse(cfg.api_base_url or "").hostname or ""
                import io
                import tarfile

                try:
                    tar = tarfile.open(fileobj=io.BytesIO(blob), mode="r")
                except tarfile.TarError as exc:
                    raise HTTPException(400, f"invalid tar: {exc}")
                appended = 0
                failed = 0
                per_folder: Dict[str, int] = {}
                async with await _open_client(session, addr, hostname) as client:
                    for member in tar.getmembers():
                        if not member.isfile():
                            continue
                        if not member.name.endswith(".mbox"):
                            continue
                        folder = (
                            member.name[: -len(".mbox")].replace("_", "/") or "INBOX"
                        )
                        f = tar.extractfile(member)
                        if f is None:
                            continue
                        data = f.read()
                        # Split on mbox From_ separators
                        msgs = _split_mbox(data)
                        try:
                            await client.ensure_folder(folder)
                        except MailboxError:
                            failed += len(msgs)
                            continue
                        for raw in msgs:
                            try:
                                await client.append_message(folder, raw)
                                appended += 1
                                per_folder[folder] = per_folder.get(folder, 0) + 1
                            except MailboxError:
                                failed += 1
                addr.miab_last_sync = datetime.utcnow()
                session.add(addr)
                await notify_mailbox_restored(
                    session,
                    addr,
                    appended=appended,
                    folders=len(per_folder),
                    failed=failed,
                )
                await session.commit()
                await session.refresh(addr)
                return RestoreMailboxResponse(
                    account=_account_to_out(addr),
                    appended=appended,
                    folders=len(per_folder),
                    failed=failed,
                    per_folder=per_folder,
                )

    # ------------------------------------------------------------------
    # IMAP read operations
    # ------------------------------------------------------------------

    @router.get("/{account_id}/folders", response_model=FolderListResponse)
    async def list_folders(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> FolderListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageRead],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    folders = await c.list_folders()
                return FolderListResponse(
                    folders=[
                        FolderOut(name=f.name, flags=f.flags, delimiter=f.delimiter)
                        for f in folders
                    ]
                )
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")

    @router.get(
        "/{account_id}/folders/{folder}/messages",
        response_model=MessageListResponse,
    )
    async def list_messages(
        account_id: int,
        folder: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        search: Optional[str] = Query(None),
    ) -> MessageListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageRead],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    total, headers = await c.list_messages(
                        folder, limit=limit, offset=offset, search=search
                    )
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")
            return MessageListResponse(
                total=total,
                limit=limit,
                offset=offset,
                messages=[
                    MessageHeaderOut(
                        uid=h.uid,
                        flags=h.flags,
                        **{"from": h.from_},
                        to=h.to,
                        cc=h.cc,
                        subject=h.subject,
                        date=h.date,
                        size=h.size,
                    )
                    for h in headers
                ],
            )

    @router.get(
        "/{account_id}/folders/{folder}/messages/{uid}",
        response_model=MessageOut,
    )
    async def get_message(
        account_id: int,
        folder: str,
        uid: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> MessageOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageRead],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    msg = await c.get_message(folder, uid)
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")
            return MessageOut(
                uid=msg.uid,
                flags=msg.flags,
                headers=msg.headers,
                text_body=msg.text_body,
                html_body=msg.html_body,
                parts=[
                    MessagePartOut(
                        content_type=p.content_type,
                        filename=p.filename,
                        content_id=p.content_id,
                        size=p.size,
                        is_attachment=p.is_attachment,
                    )
                    for p in msg.parts
                ],
                raw_size=msg.raw_size,
            )

    @router.post(
        "/{account_id}/folders/{folder}/messages/{uid}/flags",
        response_model=Dict[str, Any],
    )
    async def set_flags(
        account_id: int,
        folder: str,
        uid: int,
        request: Request,
        body: FlagsRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageRead],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    if body.seen is not None:
                        await c.mark_seen(folder, uid, seen=body.seen)
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")
            return {"uid": uid, "seen": body.seen}

    @router.post(
        "/{account_id}/folders/{folder}/messages/{uid}/move",
        response_model=Dict[str, Any],
    )
    async def move_message(
        account_id: int,
        folder: str,
        uid: int,
        request: Request,
        body: MoveRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageRead],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    await c.move(folder, uid, body.destination)
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")
            return {"uid": uid, "moved_to": body.destination}

    @router.delete(
        "/{account_id}/folders/{folder}/messages/{uid}",
        response_model=Dict[str, Any],
    )
    async def delete_message(
        account_id: int,
        folder: str,
        uid: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageRead],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    await c.delete(folder, uid)
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")
            return {"uid": uid, "deleted": True}

    # ------------------------------------------------------------------
    # Self-service alias / quota / pricing (SCRIP-charged)
    # ------------------------------------------------------------------

    @router.get("/domains", response_model=MailDomainsResponse)
    async def get_mail_domains(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> MailDomainsResponse:
        """Return the list of mail domains a user may pick from when
        creating a new mailbox or alias.

        The list is the admin-curated ``miab/managed_domains`` setting
        (set via :func:`save_miab_config_to_settings`). When the curated
        list is empty but MiaB is configured, we perform a one-shot
        live import from the MiaB admin API (``client.get_domains()``)
        and persist the result, so the first user to open the
        new-mailbox dropdown bootstraps the cache for everyone.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountListOwn],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                domains = [d for d in cfg.managed_domains if d]
                if not domains and cfg.configured:
                    try:
                        async with MailInABoxClient(cfg) as client:
                            fetched = await client.get_domains()
                    except MiaBError:
                        fetched = []
                    if fetched:
                        cfg.managed_domains = fetched
                        # Persist via a fresh root session so the perm
                        # check in set_setting (which would deny regular
                        # users) is bypassed for this bootstrap write.
                        async with get_session(
                            engine, user_id=SYSTEM_USER_ID
                        ) as sys_session:
                            await save_miab_config_to_settings(sys_session, cfg)
                        domains = fetched
                return MailDomainsResponse(
                    domains=sorted(set(d.lower() for d in domains)),
                    default_domain=(
                        cfg.default_domain.lower() if cfg.default_domain else None
                    ),
                )

    @router.get("/pricing", response_model=MailPricingResponse)
    async def get_mail_pricing(
        request: Request,
        domain: Optional[str] = None,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> MailPricingResponse:
        from txwtf.core.mail_pricing import (
            get_alias_create_price,
            get_quota_upgrade_price_per_gb,
            resolve_mailbox_sku,
        )

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountListOwn],
            ) as session:
                norm_domain = domain.lower() if domain else None
                alias = await get_alias_create_price(session, domain=norm_domain)
                per_gb = await get_quota_upgrade_price_per_gb(
                    session, domain=norm_domain
                )
                mailbox_daily: Optional[str] = None
                if norm_domain:
                    sku = await resolve_mailbox_sku(session, norm_domain)
                    if sku is not None and sku.daily_scrip_cost is not None:
                        mailbox_daily = str(sku.daily_scrip_cost)
                return MailPricingResponse(
                    alias_create_scrip=str(alias),
                    quota_upgrade_per_gb_scrip=str(per_gb),
                    mailbox_daily_scrip=mailbox_daily,
                    mailbox_pricing_domain=norm_domain,
                )

    @router.get(
        "/accounts/{account_id}/aliases",
        response_model=AliasListResponse,
    )
    async def list_my_aliases(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AliasListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAliasManageOwn],
            ) as session:
                # Confirm ownership of the parent mailbox before
                # leaking its alias list.
                await _get_owned_account(session, token_payload["user_id"], account_id)
                rows = (
                    (
                        await session.execute(
                            select(EmailAddress)
                            .where(
                                EmailAddress.parent_address_id == account_id,
                                EmailAddress.address_type == EmailAddressType.ALIAS,
                                EmailAddress.status != MailboxStatus.DELETED,
                            )
                            .order_by(EmailAddress.email)
                        )
                    )
                    .scalars()
                    .all()
                )
                return AliasListResponse(
                    aliases=[
                        AliasOut(
                            id=r.id,
                            address=r.email,
                            forwards_to=(
                                (r.forward_targets or "").split(",")
                                if r.forward_targets
                                else []
                            ),
                            permitted_senders=None,
                            parent_address_id=r.parent_address_id,
                        )
                        for r in rows
                    ]
                )

    @router.post(
        "/accounts/{account_id}/aliases",
        response_model=AliasOut,
    )
    async def create_my_alias(
        account_id: int,
        request: Request,
        body: CreateAliasRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AliasOut:
        """Create a new forwarding alias on a mailbox the caller owns.

        Charges the caller the configured SCRIP price for alias
        creation (see ``mail_pricing.get_alias_create_price``). The
        alias row is created with ``parent_address_id`` set to the
        owning mailbox so a future ownership transfer cascades.
        """
        from txwtf.core.mail_pricing import charge_for_alias_creation

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAliasManageOwn],
            ) as session:
                user_id = token_payload["user_id"]
                parent = await _get_owned_account(session, user_id, account_id)
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")

                alias_addr = str(body.address).lower()
                if "@" not in alias_addr:
                    raise HTTPException(400, "alias address must be local@domain")
                domain = alias_addr.split("@", 1)[1]

                # Constrain the alias to the same domain as the mailbox the
                # caller owns. On a shared Mail-in-a-Box that serves many
                # domains this stops a user who owns a mailbox on one domain
                # from minting an alias on an unrelated (e.g. another tenant's)
                # domain and hijacking its inbound mail.
                if domain != (parent.domain or "").lower():
                    raise HTTPException(
                        403,
                        "alias domain must match the owning mailbox domain "
                        f"({parent.domain})",
                    )

                # Default forwarding target to the parent mailbox when
                # the client doesn't provide one.
                forwards_to: List[str] = [str(x).lower() for x in body.forwards_to] or [
                    parent.email
                ]

                # Reject duplicates.
                existing = (
                    await session.execute(
                        select(EmailAddress).where(EmailAddress.email == alias_addr)
                    )
                ).scalar_one_or_none()
                if existing is not None and existing.status != MailboxStatus.DELETED:
                    raise HTTPException(409, f"alias {alias_addr} already exists")

                permitted_senders = (
                    [str(x).lower() for x in body.permitted_senders]
                    if body.permitted_senders
                    else None
                )

                async with MailInABoxClient(cfg) as client:
                    # Best-effort hijack guard against the shared mail server:
                    # never alias over an address that already exists there as
                    # a real mailbox, nor over a server-side alias we can't
                    # prove the caller already owns via an existing local row.
                    try:
                        if await client.get_user(alias_addr) is not None:
                            raise HTTPException(
                                409,
                                f"{alias_addr} is already a mailbox on the "
                                "mail server",
                            )
                        remote_aliases = await client.get_aliases()
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))

                    remote_alias_set = set()
                    for group in remote_aliases or []:
                        entries = (
                            group.get("aliases", []) if isinstance(group, dict) else []
                        )
                        for entry in entries:
                            addr = (
                                entry.get("address")
                                if isinstance(entry, dict)
                                else entry
                            )
                            if addr:
                                remote_alias_set.add(str(addr).lower())

                    caller_owns_existing = (
                        existing is not None and existing.owner_user_id == user_id
                    )
                    if alias_addr in remote_alias_set and not caller_owns_existing:
                        raise HTTPException(
                            409,
                            f"alias {alias_addr} already exists on the mail server",
                        )

                    try:
                        await client.add_alias(
                            alias_addr,
                            forwards_to,
                            permitted_senders=permitted_senders,
                        )
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))

                if existing is not None:
                    row = existing
                    row.address_type = EmailAddressType.ALIAS
                    row.owner_user_id = user_id
                    row.owner_type = "user"
                    row.forward_targets = ",".join(forwards_to)
                    row.parent_address_id = parent.id
                    row.status = MailboxStatus.ACTIVE
                    row.miab_synced = True
                    row.miab_last_sync = datetime.utcnow()
                else:
                    row = EmailAddress(
                        email=alias_addr,
                        domain=domain,
                        address_type=EmailAddressType.ALIAS,
                        owner_user_id=user_id,
                        owner_type="user",
                        forward_targets=",".join(forwards_to),
                        parent_address_id=parent.id,
                        status=MailboxStatus.ACTIVE,
                        miab_synced=True,
                        miab_last_sync=datetime.utcnow(),
                    )
                session.add(row)
                await session.flush()  # need row.id for the SCRIP debit ref

                # Charge AFTER the alias is provisioned on MiaB so a
                # MiaB failure short-circuits the transaction without
                # touching SCRIP. If the SCRIP debit fails (insufficient
                # funds) the session.rollback() in get_session() will
                # leave the local row uncommitted but the MiaB alias
                # will remain — handled by the reconciler.
                try:
                    charged = await charge_for_alias_creation(
                        session,
                        user_id,
                        alias_email_address_id=row.id,
                        domain=domain,
                    )
                except Exception:
                    # Roll back MiaB to keep state consistent.
                    async with MailInABoxClient(cfg) as client:
                        try:
                            await client.remove_alias(alias_addr)
                        except MiaBError:
                            pass
                    raise

                await session.commit()
                await session.refresh(row)
                return AliasOut(
                    id=row.id,
                    address=row.email,
                    forwards_to=forwards_to,
                    permitted_senders=permitted_senders,
                    parent_address_id=row.parent_address_id,
                    scrip_charged=str(charged),
                )

    @router.delete(
        "/accounts/{account_id}/aliases/{alias_id}",
        response_model=Dict[str, Any],
    )
    async def delete_my_alias(
        account_id: int,
        alias_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAliasManageOwn],
            ) as session:
                user_id = token_payload["user_id"]
                # Ownership of the parent mailbox is what governs alias
                # deletion (the alias itself may still be ALIAS-typed
                # in DB even if owner_user_id is set).
                await _get_owned_account(session, user_id, account_id)
                alias = await session.get(EmailAddress, alias_id)
                if alias is None or alias.address_type != EmailAddressType.ALIAS:
                    raise HTTPException(404, "Alias not found")
                if alias.parent_address_id != account_id:
                    raise HTTPException(404, "Alias not found on this mailbox")
                if alias.status == MailboxStatus.DELETED:
                    raise HTTPException(410, "Alias already deleted")
                cfg = await get_miab_config_from_settings(session)
                if cfg.configured:
                    async with MailInABoxClient(cfg) as client:
                        try:
                            await client.remove_alias(alias.email)
                        except MiaBError as exc:
                            logger.warning(
                                "MiaB remove_alias(%s) failed: %s",
                                alias.email,
                                exc,
                            )
                alias.status = MailboxStatus.DELETED
                alias.miab_synced = True
                alias.miab_last_sync = datetime.utcnow()
                session.add(alias)
                await session.commit()
                # Alias deletion does NOT refund SCRIP — the charge
                # was for the act of provisioning, not for the
                # alias's continued existence.
                return {"deleted": alias.email, "id": alias_id}

    @router.post(
        "/accounts/{account_id}/quota",
        response_model=QuotaUpgradeResponse,
    )
    async def upgrade_my_quota(
        account_id: int,
        request: Request,
        body: QuotaUpgradeRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> QuotaUpgradeResponse:
        """Permanently add ``additional_gb`` of storage to a mailbox
        the caller owns. Charges SCRIP per GB; updates MiaB's stored
        quota and the local row in one transaction.
        """
        from txwtf.core.mail_pricing import charge_for_quota_upgrade

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailQuotaUpgradeOwn],
            ) as session:
                user_id = token_payload["user_id"]
                addr = await _get_owned_account(session, user_id, account_id)
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(503, "Mail-in-a-Box is not configured")

                charged = await charge_for_quota_upgrade(
                    session,
                    user_id,
                    addr.id,
                    body.additional_gb,
                    domain=addr.domain,
                )

                new_quota_mb = (addr.quota_mb or 0) + body.additional_gb * 1024
                async with MailInABoxClient(cfg) as client:
                    try:
                        await client.set_quota(addr.email, new_quota_mb)
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))

                addr.quota_mb = new_quota_mb
                addr.miab_synced = True
                addr.miab_last_sync = datetime.utcnow()
                session.add(addr)
                await session.commit()
                await session.refresh(addr)
                return QuotaUpgradeResponse(
                    account=_account_to_out(addr),
                    scrip_charged=str(charged),
                )

    # ------------------------------------------------------------------
    # SMTP send
    # ------------------------------------------------------------------

    @router.post("/{account_id}/send", response_model=SendResponse)
    async def send_message(
        account_id: int,
        request: Request,
        body: SendRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SendResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMessageSend],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            # Decode + size-cap attachments before opening the SMTP
            # connection so a bad payload fails fast.
            import base64 as _b64

            attachments_tuples: List = []
            total_bytes = 0
            for att in body.attachments:
                try:
                    raw = _b64.b64decode(att.data_base64, validate=True)
                except Exception:
                    raise HTTPException(
                        400,
                        f"attachment {att.filename!r}: invalid base64 payload",
                    )
                total_bytes += len(raw)
                if total_bytes > MAX_ATTACHMENT_TOTAL_BYTES:
                    raise HTTPException(
                        413,
                        f"total attachment size exceeds "
                        f"{MAX_ATTACHMENT_TOTAL_BYTES // (1024 * 1024)} MB",
                    )
                attachments_tuples.append((att.filename, att.content_type, raw))
            # Hydrate UserFile-backed attachments. Owner-or-shared
            # filter mirrors what ``GET /social/files`` already allows
            # the caller to discover, so this endpoint cannot exfiltrate
            # files the caller couldn't already list.
            if body.existing_file_ids:
                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    raise HTTPException(500, "Storage backend not initialized")
                async with get_session(
                    engine,
                    user_id=token_payload["user_id"],
                ) as fs_session:
                    file_stmt = select(UserFile).where(
                        UserFile.id.in_(body.existing_file_ids),
                        UserFile.deleted == False,  # noqa: E712
                    )
                    file_rows = (await fs_session.execute(file_stmt)).scalars().all()
                ids_returned = {f.id for f in file_rows}
                missing = set(body.existing_file_ids) - ids_returned
                if missing:
                    raise HTTPException(
                        404,
                        f"file id(s) not found: {sorted(missing)}",
                    )
                caller_id = token_payload["user_id"]
                for f in file_rows:
                    if (
                        f.user_id != caller_id
                        and not f.is_global
                        and f.shared_with_group_id is None
                    ):
                        raise HTTPException(
                            403,
                            f"file {f.id} is not accessible to caller",
                        )
                # Preserve user-requested order.
                by_id = {f.id: f for f in file_rows}
                for fid in body.existing_file_ids:
                    f = by_id[fid]
                    try:
                        payload = await storage.retrieve(f.storage_key)
                    except Exception as exc:  # pragma: no cover - backend-specific
                        raise HTTPException(
                            502,
                            f"storage retrieve failed for file {f.id}: {exc}",
                        )
                    total_bytes += len(payload)
                    if total_bytes > MAX_ATTACHMENT_TOTAL_BYTES:
                        raise HTTPException(
                            413,
                            f"total attachment size exceeds "
                            f"{MAX_ATTACHMENT_TOTAL_BYTES // (1024 * 1024)} MB",
                        )
                    attachments_tuples.append((f.original_name, f.mime_type, payload))
            # Guard against SMTP/MIME header injection: these values are written
            # verbatim into message headers, so a CR/LF would let a caller forge
            # extra headers or a body.
            subject = _reject_header_newlines(body.subject, "subject")
            in_reply_to = _reject_header_newlines(body.in_reply_to, "in_reply_to")
            references = _reject_header_newlines(body.references, "references")
            outgoing = OutgoingMessage(
                to=[str(x) for x in body.to],
                subject=subject,
                body_text=body.body_text,
                body_html=body.body_html,
                cc=[str(x) for x in body.cc],
                bcc=[str(x) for x in body.bcc],
                reply_to=str(body.reply_to) if body.reply_to else None,
                in_reply_to=in_reply_to,
                references=references,
                attachments=attachments_tuples,
            )
            try:
                async with client as c:
                    msg_id = await c.send(outgoing)
            except MailboxError as exc:
                raise HTTPException(502, f"SMTP error: {exc}")
            return SendResponse(message_id=msg_id)

    @router.post(
        "/{account_id}/folders/{folder}/messages/{uid}/attachments/{attachment_index}/save-to-files",
        response_model=SaveAttachmentResponse,
    )
    async def save_mail_attachment_to_userfile(
        account_id: int,
        folder: str,
        uid: int,
        attachment_index: int,
        request: Request,
        body: SaveAttachmentRequest = Body(default_factory=SaveAttachmentRequest),
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SaveAttachmentResponse:
        """Persist the Nth attachment of mail message ``uid`` into the
        caller's ``UserFile`` set.

        The caller is the *owner* of the mailbox (verified via
        :func:`_get_owned_account`) and must also hold
        :attr:`PermissionCode.SocialFileUploadAsUser`, the same
        permission required by ``POST /social/files``. Bytes are
        re-fetched from IMAP, stored via the active storage backend,
        and a ``UserFile`` row is created so the file shows up in the
        caller's media-picker / posts attachment surface.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[
                    PermissionCode.MailMessageRead,
                    PermissionCode.SocialFileUploadAsUser,
                ],
            ) as session:
                addr = await _get_owned_account(
                    session, token_payload["user_id"], account_id
                )
                cfg = await get_miab_config_from_settings(session)
                host = _miab_hostname(cfg.api_url)
                client = await _open_client(session, addr, host)
            try:
                async with client as c:
                    filename, content_type, payload = await c.get_attachment_bytes(
                        folder, uid, attachment_index
                    )
            except MailboxError as exc:
                raise HTTPException(502, f"IMAP error: {exc}")

            try:
                storage = get_storage_backend()
            except RuntimeError:
                raise HTTPException(500, "Storage backend not initialized")

            # Enforce the same per-file size cap the upload endpoint
            # uses so we don't quietly bypass it.
            max_size = storage.config.max_file_size
            if max_size and len(payload) > max_size:
                raise HTTPException(
                    413,
                    f"attachment too large for storage backend: "
                    f"{len(payload)} > {max_size} bytes",
                )

            # Storage-quota check (mirrors the upload endpoint).
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
            ) as q_session:
                from txwtf.core.model import User
                from sqlmodel import func, select as sm_select

                user_row = (
                    (
                        await q_session.execute(
                            sm_select(User).where(User.id == token_payload["user_id"])
                        )
                    )
                    .scalars()
                    .first()
                )
                if user_row is not None:
                    storage_limit = user_row.storage_limit or (2 * 1024 * 1024 * 1024)
                    usage_stmt = sm_select(
                        func.coalesce(func.sum(UserFile.file_size), 0)
                    ).where(
                        UserFile.user_id == token_payload["user_id"],
                        UserFile.deleted == False,  # noqa: E712
                    )
                    current_usage = int(
                        (await q_session.execute(usage_stmt)).scalar() or 0
                    )
                    if current_usage + len(payload) > storage_limit:
                        raise HTTPException(
                            413,
                            f"Storage limit exceeded. You have "
                            f"{storage_limit - current_usage:,} bytes "
                            f"remaining of {storage_limit:,} total.",
                        )

                stored = await storage.store(
                    file_data=payload,
                    filename=filename,
                    mime_type=content_type,
                    user_id=token_payload["user_id"],
                )
                checksum = hashlib.sha256(payload).hexdigest()
                user_file = UserFile(
                    user_id=token_payload["user_id"],
                    original_name=filename,
                    mime_type=content_type,
                    file_size=len(payload),
                    storage_backend=stored.backend_type,
                    storage_key=stored.storage_key,
                    preview_storage_key=stored.preview_storage_key,
                    checksum_sha256=getattr(stored, "checksum", None) or checksum,
                    cached_url=stored.public_url,
                    description=body.description
                    or (f"Saved from mail attachment " f"(uid={uid}, folder={folder})"),
                    alt_text=body.alt_text,
                )
                q_session.add(user_file)
                await q_session.commit()
                await q_session.refresh(user_file)
                file_id = user_file.id
                file_size = user_file.file_size
                file_name = user_file.original_name
                file_mime = user_file.mime_type
                file_url = stored.public_url

            return SaveAttachmentResponse(
                id=file_id,
                original_name=file_name,
                mime_type=file_mime,
                file_size=file_size,
                url=file_url,
            )

    return router
