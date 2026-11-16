"""
TX.WTF Mail Admin API

FastAPI router (mounted at ``/admin/mail``) for administrators to:

* inspect Mail-in-a-Box health and the domains it serves,
* provision / suspend / delete mailboxes for txwtf users,
* manage forwarding aliases,
* reconcile drift between the local ``emailaddress`` table and MiaB.

This implements **Item 5** of ``docs/roadmap/MIAB_WEBMAIL_PLAN.md``.
"""

import csv
import io
import logging
import secrets
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select, func, case
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session
from txwtf.core.mail_crypto import encrypt_password
from txwtf.core import get_setting
from txwtf.core.mailinabox import (
    MailInABoxClient,
    MiaBError,
    get_miab_config_from_settings,
)
from txwtf.core.model import EmailAddress, EmailAddressType, MailboxStatus, User
from txwtf.core.mailbox_notify import (
    notify_mailbox_deleted,
    notify_mailbox_provisioned,
    notify_mailbox_resumed,
    notify_mailbox_suspended,
    notify_mailbox_transferred,
)

logger = logging.getLogger(__name__)


# ============================================================================
# Pydantic request / response models
# ============================================================================


class MiaBStatusResponse(BaseModel):
    enabled: bool
    configured: bool
    api_url: Optional[str] = None
    version: Optional[str] = None
    success: bool
    error: Optional[str] = None
    domains_count: Optional[int] = None


class DomainsResponse(BaseModel):
    domains: List[str]


class DomainStat(BaseModel):
    domain: str
    account_count: int
    alias_count: int


class DomainStatsResponse(BaseModel):
    stats: List[DomainStat]


class DomainsImportResponse(BaseModel):
    imported: List[str]
    count: int


class ManagedDomainsRequest(BaseModel):
    domains: List[str]


class ManagedDomainsResponse(BaseModel):
    domains: List[str]
    default_domain: Optional[str] = None


class EmailAddressOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    domain: str
    address_type: str
    owner_user_id: Optional[int] = None
    owner_group_id: Optional[int] = None
    owner_type: str
    quota_mb: int
    quota_used_bytes: int
    status: str
    miab_synced: bool
    miab_last_sync: Optional[datetime] = None
    miab_sync_error: Optional[str] = None
    forward_targets: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    owner_username: Optional[str] = None


class AccountListResponse(BaseModel):
    accounts: List[EmailAddressOut]
    total: int


class AccountCreateRequest(BaseModel):
    email: EmailStr
    owner_user_id: int
    password: Optional[str] = Field(
        default=None,
        description="MiaB password. Generated automatically if omitted.",
    )
    quota_mb: Optional[int] = Field(default=None, ge=0)
    address_type: str = Field(
        default=EmailAddressType.ADDITIONAL.value,
        description="primary | additional | shared | system",
    )
    privileges: Optional[List[str]] = Field(
        default=None, description="MiaB privileges (e.g. ['admin'])."
    )


class AccountCreateResponse(BaseModel):
    account: EmailAddressOut
    generated_password: Optional[str] = Field(
        default=None,
        description="Returned only when the password was auto-generated. Surface to the admin once and never again.",
    )


class BulkRowError(BaseModel):
    row: int
    email: Optional[str] = None
    error: str


class AccountTransferRequest(BaseModel):
    new_owner_user_id: int


class BulkAccountResponse(BaseModel):
    created: List[EmailAddressOut]
    errors: List[BulkRowError]


class AliasIn(BaseModel):
    address: EmailStr
    forwards_to: List[str]
    permitted_senders: Optional[List[str]] = None


class AliasOut(BaseModel):
    address: str
    forwards_to: List[str]
    permitted_senders: Optional[List[str]] = None
    auto: bool = False


class AliasListResponse(BaseModel):
    aliases: List[AliasOut]


class SyncOpsResponse(BaseModel):
    miab_only: List[str]
    db_only: List[str]
    pushed_to_miab: List[str]
    updated_status: List[str]
    errors: List[str]


# --- Per-domain mailbox pricing -------------------------------------------


class DomainPricing(BaseModel):
    """Pricing for a single domain.

    ``mailbox_daily_scrip`` controls the per-day SCRIP charge for new
    mailboxes on the domain (backed by a ``quota-mailbox-<domain>``
    :class:`BillingSKU`). ``alias_create_scrip`` and
    ``storage_scrip_per_gb`` are one-time / per-GB-day charges backed
    by the ``mail_alias_create_scrip_price_<domain>`` and
    ``mail_quota_upgrade_scrip_per_gb_<domain>`` settings.

    A ``None`` value means "fall back to the platform-wide default"
    (the ``quota-mailbox-default`` SKU or the un-suffixed setting).
    """

    domain: str
    mailbox_daily_scrip: Optional[str] = None
    mailbox_enabled: bool = True
    alias_create_scrip: Optional[str] = None
    storage_scrip_per_gb: Optional[str] = None


class DomainPricingListResponse(BaseModel):
    """Pricing for every managed domain plus the platform default."""

    pricing: List[DomainPricing]
    default: DomainPricing


class DomainPricingUpsertRequest(BaseModel):
    """Set or clear the per-domain pricing fields.

    Each field accepts a non-negative decimal string. Pass ``""``
    (empty string) to clear the override and fall back to the
    platform-wide default. Omit a field entirely to leave it
    unchanged.
    """

    mailbox_daily_scrip: Optional[str] = None
    mailbox_enabled: Optional[bool] = None
    alias_create_scrip: Optional[str] = None
    storage_scrip_per_gb: Optional[str] = None


# ============================================================================
# Helpers
# ============================================================================


def _gen_password(length: int = 20) -> str:
    """Generate a cryptographically random URL-safe password."""
    return secrets.token_urlsafe(length)


def _account_to_out(
    addr: EmailAddress, owner_username: Optional[str] = None
) -> EmailAddressOut:
    return EmailAddressOut(
        id=addr.id,
        email=addr.email,
        domain=addr.domain,
        address_type=(
            addr.address_type.value
            if hasattr(addr.address_type, "value")
            else str(addr.address_type)
        ),
        owner_user_id=addr.owner_user_id,
        owner_group_id=addr.owner_group_id,
        owner_type=addr.owner_type,
        quota_mb=addr.quota_mb,
        quota_used_bytes=addr.quota_used_bytes,
        status=addr.status.value if hasattr(addr.status, "value") else str(addr.status),
        miab_synced=addr.miab_synced,
        miab_last_sync=addr.miab_last_sync,
        miab_sync_error=addr.miab_sync_error,
        forward_targets=addr.forward_targets,
        created_at=addr.created_at,
        updated_at=addr.updated_at,
        owner_username=owner_username,
    )


def _flatten_users(users_grouped: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for d in users_grouped or []:
        for u in d.get("users", []):
            u = dict(u)
            u.setdefault("domain", d.get("domain"))
            out.append(u)
    return out


# ============================================================================
# Router
# ============================================================================


def get_admin_mail_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Mail administration router. Mount at ``/admin/mail``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["admin-mail"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            502: {"description": "Mail-in-a-Box upstream error"},
        },
    )

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    # ------------------------------------------------------------------
    # Status / domains
    # ------------------------------------------------------------------

    @router.get("/status", response_model=MiaBStatusResponse)
    async def get_status(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> MiaBStatusResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMiabAdmin],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                if not cfg.configured:
                    return MiaBStatusResponse(
                        enabled=cfg.enabled,
                        configured=False,
                        api_url=cfg.api_url or None,
                        success=False,
                        error="Mail-in-a-Box is not configured",
                    )
                async with MailInABoxClient(cfg) as client:
                    health = await client.health_check()
                    domains_count: Optional[int] = None
                    if health.get("success"):
                        try:
                            domains = await client.get_domains()
                            domains_count = len(domains)
                        except MiaBError:
                            domains_count = None
                    return MiaBStatusResponse(
                        enabled=cfg.enabled,
                        configured=True,
                        api_url=cfg.api_url,
                        version=health.get("version"),
                        success=bool(health.get("success")),
                        error=health.get("error"),
                        domains_count=domains_count,
                    )

    @router.get("/domains", response_model=DomainsResponse)
    async def list_domains(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> DomainsResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountListAll],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                async with MailInABoxClient(cfg) as client:
                    try:
                        domains = await client.get_domains()
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))
                return DomainsResponse(domains=domains)

    @router.get("/domain-stats", response_model=DomainStatsResponse)
    async def domain_stats(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> DomainStatsResponse:
        """Per-domain account + alias counts from the local DB.

        Returns one row per domain that appears on any EmailAddress row.
        Counts split mailboxes (non-ALIAS address types) from aliases.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountListAll],
            ) as session:
                is_alias = EmailAddress.address_type == EmailAddressType.ALIAS
                stmt = (
                    select(
                        EmailAddress.domain,
                        func.sum(case((is_alias, 0), else_=1)).label("accounts"),
                        func.sum(case((is_alias, 1), else_=0)).label("aliases"),
                    )
                    .group_by(EmailAddress.domain)
                    .order_by(EmailAddress.domain)
                )
                rows = (await session.execute(stmt)).all()
                stats = [
                    DomainStat(
                        domain=r.domain or "",
                        account_count=int(r.accounts or 0),
                        alias_count=int(r.aliases or 0),
                    )
                    for r in rows
                ]
                return DomainStatsResponse(stats=stats)

    @router.post("/domains/import", response_model=DomainsImportResponse)
    async def import_domains(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> DomainsImportResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMiabAdmin],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                async with MailInABoxClient(cfg) as client:
                    try:
                        domains = await client.get_domains()
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))
                cfg.managed_domains = domains
                from txwtf.core.mailinabox import save_miab_config_to_settings

                await save_miab_config_to_settings(session, cfg)
                return DomainsImportResponse(imported=domains, count=len(domains))

    @router.get("/managed-domains", response_model=ManagedDomainsResponse)
    async def get_managed_domains(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ManagedDomainsResponse:
        """Return the admin-curated list of domains exposed to users
        in the new-mailbox / new-alias dropdowns.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMiabAdmin],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                return ManagedDomainsResponse(
                    domains=sorted({d.lower() for d in cfg.managed_domains if d}),
                    default_domain=(
                        cfg.default_domain.lower() if cfg.default_domain else None
                    ),
                )

    @router.put("/managed-domains", response_model=ManagedDomainsResponse)
    async def put_managed_domains(
        body: ManagedDomainsRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ManagedDomainsResponse:
        """Replace the admin-curated managed-domains list. Pass an empty
        array to clear (which re-enables the lazy MiaB import in
        :func:`get_mail_domains`).
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMiabAdmin],
            ) as session:
                cleaned = sorted(
                    {d.strip().lower() for d in body.domains if d and d.strip()}
                )
                cfg = await get_miab_config_from_settings(session)
                cfg.managed_domains = cleaned
                from txwtf.core.mailinabox import save_miab_config_to_settings

                await save_miab_config_to_settings(session, cfg)
                return ManagedDomainsResponse(
                    domains=cleaned,
                    default_domain=(
                        cfg.default_domain.lower() if cfg.default_domain else None
                    ),
                )

    # ------------------------------------------------------------------
    # Per-domain pricing (SCRIP)
    # ------------------------------------------------------------------

    @router.get("/pricing", response_model=DomainPricingListResponse)
    async def list_domain_pricing(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> DomainPricingListResponse:
        """Return the pricing tier for every managed domain plus the
        platform-wide default. Unset per-domain values are returned as
        ``None`` so the UI can render "(default)" placeholders.
        """
        from txwtf.core.billing import get_sku, BillingError
        from txwtf.core.mail_pricing import (
            ALIAS_CREATE_PRICE_KEY,
            MAILBOX_DEFAULT_SKU_CODE,
            QUOTA_UPGRADE_PRICE_PER_GB_KEY,
            alias_create_price_key,
            mailbox_sku_code,
            quota_upgrade_price_key,
        )

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                domains = sorted({d.lower() for d in cfg.managed_domains if d})

                async def _sku_pair(code: str):
                    try:
                        sku = await get_sku(session, code)
                    except BillingError:
                        return None, True
                    return (
                        str(sku.daily_scrip_cost)
                        if sku.daily_scrip_cost is not None
                        else None
                    ), bool(sku.enabled)

                async def _setting(key):
                    from txwtf.core.errors import SettingsError

                    try:
                        if isinstance(key, (list, tuple)):
                            raw = await get_setting(session, *key, default=None)
                        else:
                            raw = await get_setting(session, key, default=None)
                    except SettingsError:
                        raw = None
                    if raw is None or raw == "":
                        return None
                    return str(raw)

                # Platform-wide default tier.
                d_mailbox_price, d_mailbox_enabled = await _sku_pair(
                    MAILBOX_DEFAULT_SKU_CODE
                )
                default_tier = DomainPricing(
                    domain="default",
                    mailbox_daily_scrip=d_mailbox_price,
                    mailbox_enabled=d_mailbox_enabled,
                    alias_create_scrip=await _setting(ALIAS_CREATE_PRICE_KEY),
                    storage_scrip_per_gb=await _setting(QUOTA_UPGRADE_PRICE_PER_GB_KEY),
                )

                tiers: List[DomainPricing] = []
                for dom in domains:
                    mailbox_price, mailbox_enabled = await _sku_pair(
                        mailbox_sku_code(dom)
                    )
                    tiers.append(
                        DomainPricing(
                            domain=dom,
                            mailbox_daily_scrip=mailbox_price,
                            mailbox_enabled=mailbox_enabled,
                            alias_create_scrip=await _setting(
                                alias_create_price_key(dom)
                            ),
                            storage_scrip_per_gb=await _setting(
                                quota_upgrade_price_key(dom)
                            ),
                        )
                    )

                return DomainPricingListResponse(pricing=tiers, default=default_tier)

    @router.put("/pricing/{domain}", response_model=DomainPricing)
    async def upsert_domain_pricing(
        domain: str,
        body: DomainPricingUpsertRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> DomainPricing:
        """Set or clear pricing fields for ``domain``.

        ``domain`` may be the literal string ``default`` to manage the
        platform-wide fallback tier. For each field: a non-empty
        decimal string sets the value, an empty string ``""`` clears
        the override (falling back to the platform-wide default), and
        an omitted field leaves the current value unchanged.
        """
        from decimal import Decimal, InvalidOperation

        from txwtf.core import set_setting
        from txwtf.core.billing import (
            BillingError,
            get_sku,
            upsert_sku,
        )
        from txwtf.core.mail_pricing import (
            ALIAS_CREATE_PRICE_KEY,
            MAILBOX_DEFAULT_SKU_CODE,
            QUOTA_UPGRADE_PRICE_PER_GB_KEY,
            alias_create_price_key,
            mailbox_sku_code,
            quota_upgrade_price_key,
        )
        from txwtf.core.model import SKUKind

        norm_domain = domain.strip().lower()
        if not norm_domain:
            raise HTTPException(400, "domain is required")
        is_default = norm_domain == "default"

        def _parse_decimal(value: str, field: str) -> Decimal:
            try:
                v = Decimal(value)
            except (InvalidOperation, ValueError):
                raise HTTPException(400, f"{field} is not a valid decimal")
            if v < 0:
                raise HTTPException(400, f"{field} must be non-negative")
            return v

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[
                    PermissionCode.BillingAdmin,
                    PermissionCode.SettingSet,
                ],
            ) as session:
                # --- Mailbox SKU ---------------------------------------------
                sku_code = (
                    MAILBOX_DEFAULT_SKU_CODE
                    if is_default
                    else mailbox_sku_code(norm_domain)
                )
                if body.mailbox_daily_scrip is not None:
                    if body.mailbox_daily_scrip == "":
                        # Clear the SKU by disabling it; remains in
                        # the DB for audit but is skipped by the
                        # resolver.
                        try:
                            sku = await get_sku(session, sku_code)
                            sku.enabled = False
                            session.add(sku)
                        except BillingError:
                            pass
                    else:
                        price = _parse_decimal(
                            body.mailbox_daily_scrip, "mailbox_daily_scrip"
                        )
                        try:
                            await upsert_sku(
                                session,
                                code=sku_code,
                                kind=SKUKind.QUOTA_MAILBOX,
                                name=(
                                    f"Daily mailbox charge ({norm_domain})"
                                    if not is_default
                                    else "Daily mailbox charge (default)"
                                ),
                                description=(
                                    "Per-day SCRIP debit for one provisioned "
                                    f"mailbox on {norm_domain}."
                                ),
                                daily_scrip_cost=price,
                                enabled=(
                                    True
                                    if body.mailbox_enabled is None
                                    else bool(body.mailbox_enabled)
                                ),
                            )
                        except BillingError as exc:
                            raise HTTPException(400, str(exc))
                elif body.mailbox_enabled is not None:
                    # Enable/disable without changing the rate.
                    try:
                        sku = await get_sku(session, sku_code)
                        sku.enabled = bool(body.mailbox_enabled)
                        session.add(sku)
                    except BillingError:
                        raise HTTPException(
                            404,
                            f"no mailbox SKU exists for {norm_domain!r}; set a "
                            f"mailbox_daily_scrip first",
                        )

                # --- Alias setting -------------------------------------------
                alias_key = (
                    ALIAS_CREATE_PRICE_KEY
                    if is_default
                    else alias_create_price_key(norm_domain)
                )
                if body.alias_create_scrip is not None:
                    alias_args = (
                        (alias_key,) if isinstance(alias_key, str) else tuple(alias_key)
                    )
                    if body.alias_create_scrip == "":
                        await set_setting(session, *alias_args, "")
                    else:
                        v = _parse_decimal(
                            body.alias_create_scrip, "alias_create_scrip"
                        )
                        await set_setting(session, *alias_args, str(v))

                # --- Storage setting -----------------------------------------
                storage_key = (
                    QUOTA_UPGRADE_PRICE_PER_GB_KEY
                    if is_default
                    else quota_upgrade_price_key(norm_domain)
                )
                if body.storage_scrip_per_gb is not None:
                    storage_args = (
                        (storage_key,)
                        if isinstance(storage_key, str)
                        else tuple(storage_key)
                    )
                    if body.storage_scrip_per_gb == "":
                        await set_setting(session, *storage_args, "")
                    else:
                        v = _parse_decimal(
                            body.storage_scrip_per_gb, "storage_scrip_per_gb"
                        )
                        await set_setting(session, *storage_args, str(v))

                await session.commit()

                # Read back the canonical view.
                async def _sku_pair(code: str):
                    try:
                        sku = await get_sku(session, code)
                    except BillingError:
                        return None, True
                    return (
                        str(sku.daily_scrip_cost)
                        if sku.daily_scrip_cost is not None
                        else None
                    ), bool(sku.enabled)

                async def _setting(key):
                    from txwtf.core.errors import SettingsError

                    try:
                        if isinstance(key, (list, tuple)):
                            raw = await get_setting(session, *key, default=None)
                        else:
                            raw = await get_setting(session, key, default=None)
                    except SettingsError:
                        raw = None
                    if raw is None or raw == "":
                        return None
                    return str(raw)

                mailbox_price, mailbox_enabled = await _sku_pair(sku_code)
                return DomainPricing(
                    domain=norm_domain,
                    mailbox_daily_scrip=mailbox_price,
                    mailbox_enabled=mailbox_enabled,
                    alias_create_scrip=await _setting(alias_key),
                    storage_scrip_per_gb=await _setting(storage_key),
                )

    # ------------------------------------------------------------------
    # Accounts (mailboxes)
    # ------------------------------------------------------------------

    @router.get("/accounts", response_model=AccountListResponse)
    async def list_accounts(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
        domain: Optional[str] = None,
        owner_user_id: Optional[int] = None,
        status: Optional[str] = None,
    ) -> AccountListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountListAll],
            ) as session:
                stmt = select(EmailAddress)
                if domain:
                    stmt = stmt.where(EmailAddress.domain == domain)
                if owner_user_id is not None:
                    stmt = stmt.where(EmailAddress.owner_user_id == owner_user_id)
                if status:
                    try:
                        st = MailboxStatus(status)
                    except ValueError:
                        raise HTTPException(400, f"invalid status: {status}")
                    stmt = stmt.where(EmailAddress.status == st)
                stmt = stmt.order_by(EmailAddress.email)
                rows = (await session.execute(stmt)).scalars().all()

                # Resolve usernames for owners
                owner_ids = {r.owner_user_id for r in rows if r.owner_user_id}
                username_by_id: Dict[int, str] = {}
                if owner_ids:
                    u_rows = (
                        await session.execute(
                            select(User.id, User.username).where(User.id.in_(owner_ids))
                        )
                    ).all()
                    username_by_id = {uid: uname for uid, uname in u_rows}

                accounts = [
                    _account_to_out(r, username_by_id.get(r.owner_user_id))
                    for r in rows
                ]
                return AccountListResponse(accounts=accounts, total=len(accounts))

    @router.post("/accounts", response_model=AccountCreateResponse)
    async def create_account(
        request: Request,
        body: AccountCreateRequest,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AccountCreateResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountCreateAny],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                addr, plaintext_returned = await _provision_account(
                    session,
                    cfg,
                    email=body.email.lower(),
                    owner_user_id=body.owner_user_id,
                    password=body.password,
                    quota_mb=body.quota_mb,
                    address_type=body.address_type,
                    privileges=body.privileges,
                )
                username = (
                    await session.execute(
                        select(User.username).where(User.id == addr.owner_user_id)
                    )
                ).scalar_one_or_none()
                return AccountCreateResponse(
                    account=_account_to_out(addr, username),
                    generated_password=plaintext_returned,
                )

    @router.post("/accounts/bulk", response_model=BulkAccountResponse)
    async def bulk_create_accounts(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
        file: UploadFile = File(
            ...,
            description="CSV with columns email,owner_user_id[,quota_mb,address_type,password]",
        ),
    ) -> BulkAccountResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountCreateAny],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                raw = (await file.read()).decode("utf-8", errors="replace")
                reader = csv.DictReader(io.StringIO(raw))
                created: List[EmailAddressOut] = []
                errors: List[BulkRowError] = []
                for i, row in enumerate(reader, start=2):  # header is row 1
                    email = (row.get("email") or "").strip().lower()
                    try:
                        owner_id_str = (row.get("owner_user_id") or "").strip()
                        if not email or not owner_id_str:
                            raise ValueError("email and owner_user_id are required")
                        owner_user_id = int(owner_id_str)
                        quota_str = (row.get("quota_mb") or "").strip()
                        quota_mb = int(quota_str) if quota_str else None
                        addr_type = (
                            row.get("address_type") or EmailAddressType.ADDITIONAL.value
                        ).strip()
                        password = (row.get("password") or "").strip() or None
                        addr, _pw = await _provision_account(
                            session,
                            cfg,
                            email=email,
                            owner_user_id=owner_user_id,
                            password=password,
                            quota_mb=quota_mb,
                            address_type=addr_type,
                        )
                        created.append(_account_to_out(addr))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(
                            BulkRowError(row=i, email=email or None, error=str(exc))
                        )
                return BulkAccountResponse(created=created, errors=errors)

    @router.post("/accounts/{account_id}/suspend", response_model=EmailAddressOut)
    async def suspend_account(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> EmailAddressOut:
        return await _set_account_status(
            engine, token_payload, account_id, MailboxStatus.SUSPENDED, suspend=True
        )

    @router.post("/accounts/{account_id}/resume", response_model=EmailAddressOut)
    async def resume_account(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> EmailAddressOut:
        return await _set_account_status(
            engine, token_payload, account_id, MailboxStatus.ACTIVE, suspend=False
        )

    @router.delete("/accounts/{account_id}", response_model=EmailAddressOut)
    async def delete_account(
        account_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> EmailAddressOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountDeleteAny],
            ) as session:
                addr = await session.get(EmailAddress, account_id)
                if addr is None:
                    raise HTTPException(404, "Account not found")
                cfg = await get_miab_config_from_settings(session)
                if cfg.configured:
                    async with MailInABoxClient(cfg) as client:
                        try:
                            await client.delete_user(addr.email)
                        except MiaBError as exc:
                            # If user already gone, proceed; otherwise surface
                            logger.warning(
                                "MiaB delete_user(%s) failed: %s", addr.email, exc
                            )
                addr.status = MailboxStatus.DELETED
                addr.miab_synced = True
                addr.miab_last_sync = datetime.utcnow()
                addr.miab_sync_error = None
                session.add(addr)
                if addr.owner_user_id:
                    await notify_mailbox_deleted(session, addr)
                await session.commit()
                await session.refresh(addr)
                return _account_to_out(addr)

    @router.post("/accounts/{account_id}/transfer", response_model=EmailAddressOut)
    async def transfer_account(
        account_id: int,
        body: AccountTransferRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> EmailAddressOut:
        """Reassign ownership of a mailbox to a different txwtf user.

        Only the local ``EmailAddress.owner_user_id`` is changed; the
        Mail-in-a-Box account itself is unchanged (same address, same
        password, same quota). Notifies both the old owner (deletion-style
        notice that the address left their account) and the new owner.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAccountUpdateAny],
            ) as session:
                addr = await session.get(EmailAddress, account_id)
                if addr is None:
                    raise HTTPException(404, "Account not found")
                if addr.status == MailboxStatus.DELETED:
                    raise HTTPException(409, "Cannot transfer a deleted account")
                if addr.address_type == EmailAddressType.ALIAS:
                    raise HTTPException(
                        400, "Aliases cannot be transferred; manage forwards instead"
                    )
                new_owner = await session.get(User, body.new_owner_user_id)
                if new_owner is None:
                    raise HTTPException(
                        404,
                        f"new_owner_user_id={body.new_owner_user_id} not found",
                    )
                old_owner_id = addr.owner_user_id
                if old_owner_id == body.new_owner_user_id:
                    # No-op transfer; just return current state.
                    return _account_to_out(addr)
                addr.owner_user_id = body.new_owner_user_id
                addr.owner_type = "user"
                session.add(addr)
                await session.commit()
                await session.refresh(addr)
                try:
                    await notify_mailbox_transferred(
                        session,
                        addr,
                        from_user_id=old_owner_id,
                        to_user_id=body.new_owner_user_id,
                    )
                    if old_owner_id is not None:
                        # Tell the previous owner the address left their
                        # account. notify_mailbox_deleted is the closest
                        # existing signal for "this is no longer yours".
                        await notify_mailbox_deleted(
                            session, addr, user_id=old_owner_id
                        )
                    await session.commit()
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "transfer_account: notification failed for %s",
                        addr.email,
                        exc_info=True,
                    )
                return _account_to_out(addr)

    # ------------------------------------------------------------------
    # Aliases
    # ------------------------------------------------------------------

    @router.get("/aliases", response_model=AliasListResponse)
    async def list_aliases(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AliasListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAliasManage],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                async with MailInABoxClient(cfg) as client:
                    try:
                        groups = await client.get_aliases()
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))
                aliases: List[AliasOut] = []
                for g in groups:
                    for a in g.get("aliases", []):
                        aliases.append(
                            AliasOut(
                                address=a.get("address", ""),
                                forwards_to=a.get("forwards_to") or [],
                                permitted_senders=a.get("permitted_senders") or None,
                                auto=bool(a.get("auto", False)),
                            )
                        )
                return AliasListResponse(aliases=aliases)

    @router.post("/aliases", response_model=AliasOut)
    async def create_alias(
        request: Request,
        body: AliasIn,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AliasOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAliasManage],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                async with MailInABoxClient(cfg) as client:
                    try:
                        await client.add_alias(
                            body.address,
                            body.forwards_to,
                            permitted_senders=body.permitted_senders,
                        )
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))
                # Mirror as DB row for tracking
                domain = body.address.split("@", 1)[1].lower()
                stmt = select(EmailAddress).where(
                    EmailAddress.email == body.address.lower()
                )
                existing = (await session.execute(stmt)).scalar_one_or_none()
                if existing is None:
                    row = EmailAddress(
                        email=body.address.lower(),
                        domain=domain,
                        address_type=EmailAddressType.ALIAS,
                        owner_type="system",
                        forward_targets=",".join(body.forwards_to),
                        status=MailboxStatus.ACTIVE,
                        miab_synced=True,
                        miab_last_sync=datetime.utcnow(),
                    )
                    session.add(row)
                else:
                    existing.forward_targets = ",".join(body.forwards_to)
                    existing.status = MailboxStatus.ACTIVE
                    existing.miab_synced = True
                    existing.miab_last_sync = datetime.utcnow()
                    session.add(existing)
                await session.commit()
                return AliasOut(
                    address=body.address,
                    forwards_to=body.forwards_to,
                    permitted_senders=body.permitted_senders,
                )

    @router.delete("/aliases/{alias_id}", response_model=Dict[str, Any])
    async def delete_alias(
        alias_id: int,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailAliasManage],
            ) as session:
                addr = await session.get(EmailAddress, alias_id)
                if addr is None or addr.address_type != EmailAddressType.ALIAS:
                    raise HTTPException(404, "Alias not found")
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                async with MailInABoxClient(cfg) as client:
                    try:
                        await client.remove_alias(addr.email)
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))
                addr.status = MailboxStatus.DELETED
                addr.miab_synced = True
                addr.miab_last_sync = datetime.utcnow()
                session.add(addr)
                await session.commit()
                return {"deleted": addr.email, "id": alias_id}

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------

    @router.post("/sync", response_model=SyncOpsResponse)
    async def sync_with_miab(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SyncOpsResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MailMiabAdmin],
            ) as session:
                cfg = await get_miab_config_from_settings(session)
                _require_configured(cfg)
                async with MailInABoxClient(cfg) as client:
                    try:
                        miab_users_grouped = await client.get_users()
                    except MiaBError as exc:
                        raise HTTPException(status_code=502, detail=str(exc))
                    miab_users = _flatten_users(miab_users_grouped)
                    miab_emails = {
                        u["email"].lower(): u for u in miab_users if u.get("email")
                    }

                    db_rows = (
                        (
                            await session.execute(
                                select(EmailAddress).where(
                                    EmailAddress.address_type != EmailAddressType.ALIAS,
                                    EmailAddress.status != MailboxStatus.DELETED,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    db_emails = {r.email.lower(): r for r in db_rows}

                    miab_only = sorted(set(miab_emails) - set(db_emails))
                    db_only = sorted(set(db_emails) - set(miab_emails))

                    pushed: List[str] = []
                    updated_status: List[str] = []
                    errors: List[str] = []

                    # 1. MiaB-only -> insert as SYSTEM rows (admin can re-assign).
                    for email in miab_only:
                        u = miab_emails[email]
                        try:
                            domain = email.split("@", 1)[1]
                            row = EmailAddress(
                                email=email,
                                domain=domain,
                                address_type=EmailAddressType.SYSTEM,
                                owner_type="system",
                                status=MailboxStatus.ACTIVE,
                                miab_synced=True,
                                miab_last_sync=datetime.utcnow(),
                            )
                            session.add(row)
                        except Exception as exc:  # noqa: BLE001
                            errors.append(f"insert {email}: {exc}")

                    # 2. DB rows missing on MiaB -> if PENDING and synced=False, push.
                    for email in db_only:
                        row = db_emails[email]
                        if row.miab_synced is False and row.status in (
                            MailboxStatus.PENDING,
                            MailboxStatus.ACTIVE,
                        ):
                            errors.append(
                                f"{email}: present in DB but missing on MiaB; "
                                "manual re-provision required (no plaintext password)"
                            )
                        else:
                            errors.append(f"{email}: present in DB but missing on MiaB")

                    # 3. Drift on existing rows: refresh sync metadata.
                    for email, row in db_emails.items():
                        if email in miab_emails and not row.miab_synced:
                            row.miab_synced = True
                            row.miab_last_sync = datetime.utcnow()
                            row.miab_sync_error = None
                            session.add(row)
                            updated_status.append(email)

                    await session.commit()
                    return SyncOpsResponse(
                        miab_only=miab_only,
                        db_only=db_only,
                        pushed_to_miab=pushed,
                        updated_status=updated_status,
                        errors=errors,
                    )

    return router


# ============================================================================
# Internal helpers (module-level so they can be unit tested)
# ============================================================================


def _require_configured(cfg) -> None:
    if not cfg.configured:
        raise HTTPException(
            status_code=503,
            detail="Mail-in-a-Box is not configured (set MIAB_API_URL/MIAB_ADMIN_*)",
        )


async def _provision_account(
    session,
    cfg,
    *,
    email: str,
    owner_user_id: int,
    password: Optional[str],
    quota_mb: Optional[int],
    address_type: str,
    privileges: Optional[List[str]] = None,
) -> tuple:
    """Create a mailbox in MiaB and persist a matching EmailAddress row.

    Returns ``(EmailAddress, generated_plaintext_password_or_None)``.
    """
    if "@" not in email:
        raise HTTPException(400, "email must be 'local@domain'")
    domain = email.split("@", 1)[1].lower()

    # If the admin has configured an explicit list of managed domains,
    # reject anything outside that list with a clear 400 rather than
    # letting MiaB return an opaque error. An empty ``managed_domains``
    # means "trust whatever MiaB knows about" and is the legacy
    # behaviour.
    if cfg.managed_domains and domain not in [d.lower() for d in cfg.managed_domains]:
        raise HTTPException(
            400,
            f"domain {domain!r} is not in the managed domain list",
        )

    # Verify the user exists.
    owner = await session.get(User, owner_user_id)
    if owner is None:
        raise HTTPException(404, f"owner user_id={owner_user_id} not found")

    # Reject duplicates.
    existing = (
        await session.execute(select(EmailAddress).where(EmailAddress.email == email))
    ).scalar_one_or_none()
    if existing is not None and existing.status != MailboxStatus.DELETED:
        raise HTTPException(409, f"email {email} already provisioned")

    try:
        addr_type = EmailAddressType(address_type)
    except ValueError:
        raise HTTPException(400, f"invalid address_type: {address_type}")

    plaintext = password
    generated = False
    if not plaintext:
        plaintext = _gen_password()
        generated = True

    if quota_mb is None:
        quota_mb = cfg.default_quota_mb

    # Push to MiaB.
    async with MailInABoxClient(cfg) as client:
        try:
            await client.create_user(
                email,
                plaintext,
                privileges=privileges,
                quota_mb=quota_mb,
            )
        except MiaBError as exc:
            # MiaB's nginx frequently returns 5xx (e.g. 504 Gateway Time-out)
            # for create_user even though the underlying provisioning has
            # completed. Verify by fetching the user and continue on success.
            recovered = False
            if exc.status >= 500 or exc.status == 0:
                try:
                    if await client.get_user(email) is not None:
                        recovered = True
                except MiaBError:
                    pass
            if not recovered:
                raise HTTPException(status_code=502, detail=f"MiaB create_user: {exc}")

    # Persist locally.
    enc_blob = await encrypt_password(session, plaintext)
    if existing is not None:
        # Re-activate a soft-deleted row.
        addr = existing
        addr.address_type = addr_type
        addr.owner_user_id = owner_user_id
        addr.owner_type = "user"
        addr.quota_mb = quota_mb
        addr.status = MailboxStatus.ACTIVE
        addr.miab_password_enc = enc_blob
        addr.miab_synced = True
        addr.miab_last_sync = datetime.utcnow()
        addr.miab_sync_error = None
    else:
        addr = EmailAddress(
            email=email,
            domain=domain,
            address_type=addr_type,
            owner_user_id=owner_user_id,
            owner_type="user",
            quota_mb=quota_mb,
            status=MailboxStatus.ACTIVE,
            miab_password_enc=enc_blob,
            miab_synced=True,
            miab_last_sync=datetime.utcnow(),
        )
    session.add(addr)
    await session.commit()
    await session.refresh(addr)

    # Attach a daily-debit QuotaContract priced per-domain when the
    # SKU exists. ``ensure_mailbox_contract`` is best-effort: it logs
    # but does not raise so a misconfigured pricing tier never leaves
    # us with a MiaB mailbox that has no local backing.
    if addr_type in (EmailAddressType.PRIMARY, EmailAddressType.ADDITIONAL):
        try:
            from txwtf.core.mail_pricing import ensure_mailbox_contract

            await ensure_mailbox_contract(
                session,
                user_id=owner_user_id,
                domain=domain,
                email_address_id=addr.id,
            )
            await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "ensure_mailbox_contract failed for %s", addr.email, exc_info=True
            )
            await session.rollback()

    try:
        await notify_mailbox_provisioned(session, addr)
        await session.commit()
    except Exception:  # noqa: BLE001
        # Notification failure must not break provisioning.
        logger.warning(
            "notify_mailbox_provisioned failed for %s", addr.email, exc_info=True
        )
    return addr, (plaintext if generated else None)


async def _set_account_status(
    engine: AsyncEngine,
    token_payload,
    account_id: int,
    new_status: MailboxStatus,
    suspend: bool,
) -> EmailAddressOut:
    """Suspend/resume by manipulating the MiaB password.

    MiaB has no first-class suspend, so we randomize the password to lock the
    user out, but don't delete the account. On resume, the admin must set a
    new password via the create-account flow or password-reset endpoint.
    """
    from txwtf.api import map_txwtf_errors  # late import to avoid cycle

    async with map_txwtf_errors():
        async with get_session(
            engine,
            user_id=token_payload["user_id"],
            required_perms=[PermissionCode.MailAccountUpdateAny],
        ) as session:
            addr = await session.get(EmailAddress, account_id)
            if addr is None:
                raise HTTPException(404, "Account not found")
            cfg = await get_miab_config_from_settings(session)
            _require_configured(cfg)
            async with MailInABoxClient(cfg) as client:
                try:
                    if suspend:
                        # Lock by setting an unguessable password.
                        await client.set_password(addr.email, _gen_password(48))
                except MiaBError as exc:
                    raise HTTPException(status_code=502, detail=str(exc))
            addr.status = new_status
            addr.miab_synced = True
            addr.miab_last_sync = datetime.utcnow()
            addr.miab_sync_error = None
            session.add(addr)
            if addr.owner_user_id:
                if suspend:
                    await notify_mailbox_suspended(
                        session, addr, reason="Suspended by administrator"
                    )
                else:
                    await notify_mailbox_resumed(session, addr)
            await session.commit()
            await session.refresh(addr)
            return _account_to_out(addr)
