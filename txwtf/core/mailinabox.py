"""
Mail-in-a-Box admin API client.

Wraps the subset of the MiaB admin HTTP API needed to provision and
manage mailboxes/aliases/domains for users of tx.wtf. Authenticates
with HTTP Basic using an admin-privileged MiaB user.

Configuration is read from globalsettings under the ``miab`` parent:

    miab/api_url             - e.g. "https://mx.xs.atxcf.sx"
    miab/admin_email         - admin user email
    miab/admin_password      - admin user password
    miab/default_domain      - default domain for new mailboxes
    miab/default_quota_mb    - default quota for new mailboxes
    miab/managed_domains     - comma-separated list (cached from get_domains)
    miab/verify_ssl          - "1" or "0" (default "1")
    miab/enabled             - "1" or "0" (default "0")    miab/auto_provision_on_register - "1" or "0" (default "1" — only takes effect when miab/enabled=1 and the admin credentials are configured)
Reference (Mail-in-a-Box admin API):

    GET  /admin/mail/users?format=json
    POST /admin/mail/users/add        (form: email, password, [privileges], [quota])
    POST /admin/mail/users/remove     (form: email)
    POST /admin/mail/users/password   (form: email, password)
    POST /admin/mail/users/quota      (form: email, quota)
    GET  /admin/mail/domains          (newline-separated list)
    GET  /admin/mail/aliases?format=json
    POST /admin/mail/aliases/add      (form: address, forwards_to, [permitted_senders])
    POST /admin/mail/aliases/remove   (form: address)
    GET  /admin/system/status?format=json
    GET  /admin/system/version
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx

logger = logging.getLogger(__name__)


class MiaBError(Exception):
    """Raised when the Mail-in-a-Box admin API returns an error."""

    def __init__(self, status: int, message: str, body: Optional[str] = None):
        super().__init__(f"MiaB error {status}: {message}")
        self.status = status
        self.message = message
        self.body = body


@dataclass
class MailInABoxConfig:
    """Configuration for a Mail-in-a-Box admin client."""

    api_url: str = ""
    admin_email: str = ""
    admin_password: str = ""
    default_domain: str = ""
    default_quota_mb: int = 1024
    managed_domains: List[str] = field(default_factory=list)
    verify_ssl: bool = True
    enabled: bool = False
    auto_provision_on_register: bool = True
    # Default high enough that admin ops like create_user (which provisions
    # dovecot/postfix entries on the MiaB host) don't time out under load.
    timeout: float = 120.0

    @property
    def configured(self) -> bool:
        """True if api_url, admin_email, and admin_password are all set."""
        return bool(self.api_url and self.admin_email and self.admin_password)


async def get_miab_config_from_settings(session) -> MailInABoxConfig:
    """Load Mail-in-a-Box configuration from globalsettings."""
    from txwtf.core import get_setting

    # MiaB settings are server-level config (not user data). They may have
    # been stamped with the user_id of whichever admin first saved them, so
    # ordinary callers with SettingReadAsOwner would otherwise fail the
    # ownership check. Bypass it here — endpoint-level permission gating
    # already restricts who can hit code paths that load these settings.
    kw = {"check_ownership": False}

    raw_domains = (
        await get_setting(session, "miab", "managed_domains", default="", **kw) or ""
    )
    domains = [d.strip() for d in raw_domains.split(",") if d.strip()]

    return MailInABoxConfig(
        api_url=(
            await get_setting(session, "miab", "api_url", default="", **kw) or ""
        ).rstrip("/"),
        admin_email=await get_setting(session, "miab", "admin_email", default="", **kw)
        or "",
        admin_password=await get_setting(
            session, "miab", "admin_password", default="", **kw
        )
        or "",
        default_domain=await get_setting(
            session, "miab", "default_domain", default="", **kw
        )
        or "",
        default_quota_mb=int(
            await get_setting(session, "miab", "default_quota_mb", default="1024", **kw)
            or "1024"
        ),
        managed_domains=domains,
        verify_ssl=(
            await get_setting(session, "miab", "verify_ssl", default="1", **kw) or "1"
        )
        == "1",
        enabled=(
            await get_setting(session, "miab", "enabled", default="0", **kw) or "0"
        )
        == "1",
        auto_provision_on_register=(
            await get_setting(
                session, "miab", "auto_provision_on_register", default="1", **kw
            )
            or "1"
        )
        == "1",
    )


async def save_miab_config_to_settings(session, config: MailInABoxConfig) -> None:
    """Persist Mail-in-a-Box configuration to globalsettings."""
    from txwtf.core import set_setting

    await set_setting(session, "miab", "api_url", config.api_url)
    await set_setting(session, "miab", "admin_email", config.admin_email)
    if config.admin_password:
        await set_setting(session, "miab", "admin_password", config.admin_password)
    await set_setting(session, "miab", "default_domain", config.default_domain)
    await set_setting(session, "miab", "default_quota_mb", str(config.default_quota_mb))
    await set_setting(
        session, "miab", "managed_domains", ",".join(config.managed_domains)
    )
    await set_setting(session, "miab", "verify_ssl", "1" if config.verify_ssl else "0")
    await set_setting(session, "miab", "enabled", "1" if config.enabled else "0")
    await set_setting(
        session,
        "miab",
        "auto_provision_on_register",
        "1" if config.auto_provision_on_register else "0",
    )


class MailInABoxClient:
    """
    Async client for the Mail-in-a-Box admin HTTP API.

    Use as an async context manager to share an underlying ``httpx.AsyncClient``
    across calls, or instantiate per-call (a new client is created each request
    if not used as a context manager).
    """

    def __init__(self, config: MailInABoxConfig):
        if not config.configured:
            raise ValueError(
                "MailInABoxConfig requires api_url, admin_email, and admin_password"
            )
        self.config = config
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self) -> "MailInABoxClient":
        self._client = self._make_client()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.config.api_url,
            auth=(self.config.admin_email, self.config.admin_password),
            verify=self.config.verify_ssl,
            timeout=self.config.timeout,
            follow_redirects=False,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        accept_text: bool = False,
    ) -> Any:
        """Issue a single request, raising :class:`MiaBError` on failure."""
        own_client = self._client is None
        client = self._client or self._make_client()
        try:
            resp = await client.request(method, path, params=params, data=data)
            if resp.status_code >= 400:
                raise MiaBError(
                    status=resp.status_code,
                    message=resp.reason_phrase or "request failed",
                    body=resp.text,
                )
            if accept_text:
                return resp.text
            ctype = resp.headers.get("content-type", "")
            if "application/json" in ctype:
                return resp.json()
            return resp.text
        except httpx.RequestError as exc:
            raise MiaBError(0, f"request error: {exc}") from exc
        finally:
            if own_client:
                await client.aclose()

    # ---- Mail users ----------------------------------------------------

    async def get_users(self) -> List[Dict[str, Any]]:
        """List all mailboxes grouped by domain.

        Returns the JSON returned by ``GET /admin/mail/users?format=json``,
        which is a list of ``{"domain": str, "users": [...]}`` records.
        """
        return await self._request(
            "GET", "/admin/mail/users", params={"format": "json"}
        )

    async def list_user_addresses(self) -> List[str]:
        """Flat list of every mailbox email address across all domains."""
        domains = await self.get_users()
        out: List[str] = []
        for entry in domains:
            for u in entry.get("users", []):
                addr = u.get("email")
                if addr:
                    out.append(addr)
        return out

    async def get_user(self, email: str) -> Optional[Dict[str, Any]]:
        """Return the user record for ``email`` if it exists, else None."""
        for entry in await self.get_users():
            for u in entry.get("users", []):
                if u.get("email", "").lower() == email.lower():
                    return u
        return None

    async def create_user(
        self,
        email: str,
        password: str,
        *,
        privileges: Optional[Sequence[str]] = None,
        quota_mb: Optional[int] = None,
    ) -> str:
        """Create a new mailbox.

        ``quota_mb`` is optional; if supplied it is set immediately after
        creation via :meth:`set_quota`.
        """
        data = {"email": email, "password": password}
        if privileges:
            data["privileges"] = ",".join(privileges)
        result = await self._request(
            "POST", "/admin/mail/users/add", data=data, accept_text=True
        )
        if quota_mb is not None:
            await self.set_quota(email, quota_mb)
        return result

    async def delete_user(self, email: str) -> str:
        return await self._request(
            "POST",
            "/admin/mail/users/remove",
            data={"email": email},
            accept_text=True,
        )

    async def set_password(self, email: str, password: str) -> str:
        return await self._request(
            "POST",
            "/admin/mail/users/password",
            data={"email": email, "password": password},
            accept_text=True,
        )

    async def set_quota(self, email: str, quota_mb: int) -> str:
        # MiaB accepts e.g. "1024M" or "0" (unlimited).
        quota_str = "0" if quota_mb <= 0 else f"{int(quota_mb)}M"
        return await self._request(
            "POST",
            "/admin/mail/users/quota",
            data={"email": email, "quota": quota_str},
            accept_text=True,
        )

    async def get_quota(self, email: str) -> Optional[Dict[str, Any]]:
        """Return the per-user quota record (``quota`` and ``box_size``)."""
        return await self._request(
            "GET",
            "/admin/mail/users/quota",
            params={"email": email, "text": "0"},
        )

    # ---- Domains -------------------------------------------------------

    async def get_domains(self) -> List[str]:
        """Return the list of domains served by the MiaB instance."""
        text = await self._request("GET", "/admin/mail/domains", accept_text=True)
        return [d.strip() for d in text.splitlines() if d.strip()]

    # ---- Aliases -------------------------------------------------------

    async def get_aliases(self) -> List[Dict[str, Any]]:
        """List aliases grouped by domain (JSON form)."""
        return await self._request(
            "GET", "/admin/mail/aliases", params={"format": "json"}
        )

    async def add_alias(
        self,
        address: str,
        forwards_to: Sequence[str],
        permitted_senders: Optional[Sequence[str]] = None,
    ) -> str:
        data: Dict[str, Any] = {
            "address": address,
            "forwards_to": ",".join(forwards_to),
        }
        if permitted_senders:
            data["permitted_senders"] = ",".join(permitted_senders)
        return await self._request(
            "POST", "/admin/mail/aliases/add", data=data, accept_text=True
        )

    async def remove_alias(self, address: str) -> str:
        return await self._request(
            "POST",
            "/admin/mail/aliases/remove",
            data={"address": address},
            accept_text=True,
        )

    # ---- System --------------------------------------------------------

    async def get_version(self) -> str:
        return (
            await self._request("GET", "/admin/system/version", accept_text=True)
        ).strip()

    async def get_system_status(self) -> Any:
        return await self._request(
            "GET", "/admin/system/status", params={"format": "json"}
        )

    async def health_check(self) -> Dict[str, Any]:
        """Lightweight reachability test. Returns ``{success, message, version?}``."""
        try:
            version = await self.get_version()
            return {"success": True, "version": version, "message": "ok"}
        except MiaBError as exc:
            return {"success": False, "message": str(exc), "status": exc.status}
        except Exception as exc:  # pragma: no cover - defensive
            return {"success": False, "message": str(exc)}
