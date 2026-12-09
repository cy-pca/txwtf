"""Async HTTP (and optional WebSocket) client for the txwtf API.

Depends only on httpx; WebSocket support needs the ``ws`` extra
(``pip install 'txwtf-client[ws]'``). Responses are plain dicts and lists
decoded from JSON, except for the few small result types defined below.
"""

from dataclasses import dataclass, field, fields
from datetime import datetime
from decimal import Decimal
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Union,
    Set,
    AsyncIterator,
    TYPE_CHECKING,
)
import asyncio
import json
import logging
from urllib.parse import quote

import httpx

try:
    import websockets
    import websockets.exceptions

    HAS_WEBSOCKETS = True
except ImportError:
    HAS_WEBSOCKETS = False
    websockets = None  # type: ignore

logger = logging.getLogger(__name__)

# httpx's own default, kept so that not passing ``timeout`` behaves as before.
DEFAULT_TIMEOUT = 5.0

# Sentinel for "argument not supplied" so callers can distinguish leaving a
# field unchanged from explicitly clearing it (e.g. tags=[] to clear).
_UNSET = object()


def _parse_datetime(value: Any) -> Optional[datetime]:
    """Parse the ISO 8601 timestamps the API returns (``...Z`` included)."""
    if value is None or isinstance(value, datetime):
        return value
    text = str(value)
    if text.endswith(("Z", "z")):
        # datetime.fromisoformat() only accepts a "Z" suffix from Python 3.11.
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _known_fields(cls: type, data: Dict[str, Any]) -> Dict[str, Any]:
    """The keys of ``data`` that are fields of dataclass ``cls``.

    Unknown keys are dropped so a newer server can add response fields
    without breaking older clients.
    """
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in data.items() if k in names}


@dataclass
class InfoSchema:
    """``GET /``: server version and start time."""

    version: str
    start_time: datetime
    message: Optional[str] = None
    code: Optional[int] = 1
    data: Optional[Dict[str, Any]] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "InfoSchema":
        kwargs = _known_fields(cls, data)
        kwargs["start_time"] = _parse_datetime(kwargs.get("start_time"))
        return cls(**kwargs)


@dataclass
class SystemLogEntry:
    """One system log entry from ``GET /logs/``."""

    id: int
    event_code: int
    user_id: Optional[int] = None
    username: Optional[str] = None
    auth_user_id: Optional[int] = None
    event_time: Optional[datetime] = None
    event_desc: Optional[str] = None
    referrer: Optional[str] = None
    user_agent: Optional[str] = None
    remote_addr: Optional[str] = None
    endpoint: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SystemLogEntry":
        kwargs = _known_fields(cls, data)
        kwargs["event_time"] = _parse_datetime(kwargs.get("event_time"))
        return cls(**kwargs)


@dataclass
class SystemLogResponse:
    """A page of system log entries from ``GET /logs/``."""

    total_count: int
    limit: int
    offset: int
    entries: List[SystemLogEntry] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SystemLogResponse":
        kwargs = _known_fields(cls, data)
        kwargs["entries"] = [
            SystemLogEntry.from_dict(entry) for entry in data.get("entries") or []
        ]
        return cls(**kwargs)


class TwoFactorRequired(Exception):
    """Raised by :meth:`TxwtfClient.login` when the account has the emailed
    second factor turned on and no ``two_factor_code`` callback was given.

    ``challenge`` is the handle to pass to :meth:`UserAPI.login_2fa` together
    with the code that was emailed; ``expires_in`` is its lifetime in seconds.
    """

    def __init__(self, response: Dict[str, Any]):
        self.challenge: str = response.get("challenge", "")
        self.expires_in: int = int(response.get("expires_in") or 0)
        self.method: str = response.get("method", "email")
        super().__init__(
            "This account requires an emailed sign-in code. Check your email "
            "and call user.login_2fa(challenge, code), or pass a "
            "two_factor_code callback to login()."
        )


class TxwtfClient:
    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        timeout: Union[float, httpx.Timeout, None] = DEFAULT_TIMEOUT,
    ):
        """Initialize a TxwtfClient.

        Can be used as an async context manager, which closes the client
        (and any open WebSocket) on exit::

            async with TxwtfClient("https://tx.wtf") as client:
                await client.login(username, password)

        Args:
            base_url: The base URL of the txwtf API server.
            token: Optional pre-existing JWT token. If provided, the client
                   will use this token for authenticated requests without
                   needing to call login().
            timeout: HTTP timeout in seconds, an ``httpx.Timeout``, or None
                   for no timeout. Defaults to httpx's 5 seconds.
        """
        from txwtf_client import __version__

        self.base_url: str = base_url.rstrip("/")
        # Names the SDK to the server, whose traffic series count clients by
        # family (txwtf.core.traffic.client_family).
        self.client: httpx.AsyncClient = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            headers={"User-Agent": f"txwtf-client/{__version__}"},
        )
        self.token: Optional[str] = token
        self.user: UserAPI = UserAPI(self)
        self.group: GroupAPI = GroupAPI(self)
        self.perms: PermsAPI = PermsAPI(self)
        self.bank: BankAPI = BankAPI(self)
        self.market: MarketAPI = MarketAPI(self)
        self.auth: AuthAPI = AuthAPI(self)
        self.site: SiteAPI = SiteAPI(self)
        self.logs: LogsAPI = LogsAPI(self)
        self.loan: LoanAPI = LoanAPI(self)
        self.stats: StatsAPI = StatsAPI(self)
        self.retention: RetentionAPI = RetentionAPI(self)
        self.traffic: TrafficAPI = TrafficAPI(self)
        self.streams: StreamAPI = StreamAPI(self)
        self.notifications: NotificationAPI = NotificationAPI(self)
        self.social: SocialAPI = SocialAPI(self)
        self.registry: RegistryAPI = RegistryAPI(self)
        self.memory: MemoryAPI = MemoryAPI(self)
        self.invite: InviteAPI = InviteAPI(self)
        self.search: SearchAPI = SearchAPI(self)
        self.billing: "BillingAPI" = BillingAPI(self)
        self.admin_billing: "AdminBillingAPI" = AdminBillingAPI(self)
        self.e2ee: "E2EEAPI" = E2EEAPI(self)
        self.email: "EmailAPI" = EmailAPI(self)
        self.media_store: "MediaStoreAPI" = MediaStoreAPI(self)
        self.admin_federation: "AdminFederationAPI" = AdminFederationAPI(self)
        self.monetization: "MonetizationAPI" = MonetizationAPI(self)
        self.admin_mail: "AdminMailAPI" = AdminMailAPI(self)
        self.guest: "GuestAPI" = GuestAPI(self)
        self.calls: "CallsAPI" = CallsAPI(self)
        self.ws: WebSocketClient = WebSocketClient(self)

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers: Dict[str, str] = kwargs.get("headers", {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        kwargs["headers"] = headers
        response: httpx.Response = await self.client.request(method, path, **kwargs)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail: Optional[str]
            try:
                detail = json.dumps(response.json())
            except Exception:
                detail = response.text
            logger.warning(
                "TxwtfClient error %s %s: %s",
                response.status_code,
                response.reason_phrase,
                detail,
            )
            raise exc
        # 204 No Content (and otherwise empty bodies) have no JSON to parse.
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def set_token(self, token: str) -> None:
        """Set the authentication token for subsequent requests."""
        self.token = token

    def clear_token(self) -> None:
        """Clear the authentication token."""
        self.token = None

    def get_token(self) -> Optional[str]:
        """Get the current authentication token."""
        return self.token

    async def login(
        self,
        username: str,
        password: str,
        expire_delta: Optional[int] = None,
        two_factor_code: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> Dict[str, Any]:
        """Convenience method to login and automatically set the token.

        Args:
            username: The username to login with.
            password: The password.
            expire_delta: Optional token expiration in seconds.
            two_factor_code: Optional callback used when the account has the
                emailed second factor turned on. It receives the challenge
                response (``challenge``, ``expires_in``) and returns the
                6-digit code (a plain value or an awaitable). Without it a
                two-factor login raises :class:`TwoFactorRequired`.

        Returns:
            The login response containing the token and user info.
        """
        response = await self.user.login(username, password, expire_delta)
        if response.get("two_factor_required"):
            if two_factor_code is None:
                raise TwoFactorRequired(response)
            code = two_factor_code(response)
            if asyncio.iscoroutine(code) or isinstance(code, asyncio.Future):
                code = await code
            response = await self.user.login_2fa(response["challenge"], str(code))
        if "token" in response:
            self.set_token(response["token"])
        return response

    async def logout(self, all: bool = False) -> Any:
        """Convenience method to logout and clear the token.

        Args:
            all: If True, logout all sessions for the user.

        Returns:
            The logout response.
        """
        response = await self.user.logout(all=all)
        self.clear_token()
        return response

    async def close(self) -> None:
        await self.client.aclose()

    async def __aenter__(self) -> "TxwtfClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self.ws._connected:
                await self.ws.disconnect()
        finally:
            await self.close()

    async def root(self) -> InfoSchema:
        data = await self.request("GET", "/")
        return InfoSchema.from_dict(data)

    async def version(self) -> str:
        root_info = await self.root()
        return root_info.version


class UserAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def register(
        self,
        username: str,
        password: str,
        verify_password: str,
        name: str,
        email: str,
        add_user_to_default_group: bool = False,
        invite_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Registers a new user.

        Args:
            username: Username for the new user
            password: Password
            verify_password: Password confirmation
            name: Display name
            email: Email address
            add_user_to_default_group: Add user to default group
            invite_code: Invite code (required if invite-only mode is enabled)
        """
        json_data = {
            "username": username,
            "password": password,
            "verify_password": verify_password,
            "name": name,
            "email": email,
            "add_user_to_default_group": add_user_to_default_group,
        }
        if invite_code is not None:
            json_data["invite_code"] = invite_code
        return await self.client.request("POST", "/user/register", json=json_data)

    async def login(
        self,
        username: str,
        password: str,
        expire_delta: Optional[int] = None,
        guest_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Logs in a user. ``guest_token``: the session token of a guest this
        client was signed in as; the response may then offer ``guest_merge``
        (see :meth:`GuestAPI.merge`).
        """
        json_data: Dict[str, Any] = {
            "username": username,
            "password": password,
        }
        if expire_delta is not None:
            json_data["expire_delta"] = expire_delta
        if guest_token is not None:
            json_data["guest_token"] = guest_token
        return await self.client.request("POST", "/user/login", json=json_data)

    async def login_2fa(self, challenge: str, code: str) -> Dict[str, Any]:
        """
        Finishes a login that returned ``two_factor_required`` with the
        emailed 6-digit code. Returns the normal login response.
        """
        return await self.client.request(
            "POST", "/user/login/2fa", json={"challenge": challenge, "code": code}
        )

    async def logout(self, all: bool = False) -> Dict[str, Any]:
        """
        Logs out the user.
        - all: bool = False (logout all sessions if True)
        """
        return await self.client.request("POST", "/user/logout", params={"all": all})

    async def sessions(self, verified_only: bool = True) -> List[Dict[str, Any]]:
        """
        Gets authorized sessions.
        - verified_only: bool = True
        """
        return await self.client.request(
            "GET", "/user/sessions", params={"verified_only": verified_only}
        )

    async def get_self(self) -> Dict[str, Any]:
        """Gets the current user's details."""
        return await self.client.request("GET", "/user/")

    async def get(
        self, user_handle: Optional[Union[int, str]] = None
    ) -> Dict[str, Any]:
        """Gets arbitrary user's details."""
        params: Dict[str, Any] = {}
        if user_handle is not None:
            if isinstance(user_handle, int):
                params["user_id"] = user_handle
            if isinstance(user_handle, str):
                params["username"] = user_handle
        return await self.client.request("GET", "/user/", params=params)

    async def all(
        self, user_handle: Optional[Union[int, str]] = None
    ) -> Union[Dict[str, Any], List[Dict[str, Any]]]:
        """
        Gets all users or a specific user given a user handle
        """
        params: Dict[str, Any] = {}
        if user_handle is not None:
            if isinstance(user_handle, int):
                params["user_id"] = user_handle
            if isinstance(user_handle, str):
                params["username"] = user_handle
        return await self.client.request("GET", "/user/all", params=params)

    async def groups(self, user_id: int) -> List[Dict[str, Any]]:
        """
        Gets groups for a user.
        - user_id: int
        """
        return await self.client.request(
            "GET", "/user/groups", params={"user_id": user_id}
        )

    async def memberships(self, user_id: int) -> List[Dict[str, Any]]:
        """
        Gets group memberships for a user with full details including is_group_admin status.
        - user_id: int

        Returns:
            List of dicts with group info and is_group_admin flag
        """
        return await self.client.request(
            "GET", "/user/memberships", params={"user_id": user_id}
        )

    async def list_paginated(
        self,
        limit: int = 50,
        offset: int = 0,
        username: Optional[str] = None,
        name: Optional[str] = None,
        email: Optional[str] = None,
        email_domain: Optional[str] = None,
        group_id: Optional[int] = None,
        order_by: str = "id",
        order_desc: bool = False,
    ) -> Dict[str, Any]:
        """
        Gets a paginated list of users with optional filtering.

        Args:
            limit: Maximum number of users to return (default 50)
            offset: Number of users to skip (default 0)
            username: Filter by username (partial match)
            name: Filter by name (partial match)
            email: Filter by email (partial match)
            email_domain: Filter by email domain (e.g., "example.com")
            group_id: Filter by group membership
            order_by: Field to order by ("id", "username", "name", "email",
                "created_time", "last_login", "last_activity")
            order_desc: Whether to order descending (default False)

        Returns:
            Dict with 'users', 'total_count', 'limit', 'offset'
        """
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "order_by": order_by,
            "order_desc": order_desc,
        }
        if username is not None:
            params["username"] = username
        if name is not None:
            params["name"] = name
        if email is not None:
            params["email"] = email
        if email_domain is not None:
            params["email_domain"] = email_domain
        if group_id is not None:
            params["group_id"] = group_id
        return await self.client.request("GET", "/user/list", params=params)

    async def profile(self, user_id: int) -> Dict[str, Any]:
        """
        Gets a user's full profile including their group memberships.

        Args:
            user_id: The user ID to get the profile for

        Returns:
            Dict with user profile data including 'groups' list
        """
        return await self.client.request("GET", f"/user/profile/{user_id}")

    async def update(
        self,
        user_id: int,
        name: Optional[str] = None,
        email: Optional[str] = None,
        password: Optional[str] = None,
        avatar_url: Optional[str] = None,
        avatar_file_id: Optional[int] = None,
        header_image_url: Optional[str] = None,
        header_image_file_id: Optional[int] = None,
        header_text: Optional[str] = None,
        card_image_url: Optional[str] = None,
        card_image_file_id: Optional[int] = None,
        description: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Updates a user's profile information.

        Args:
            user_id: The user ID to update
            name: New name (optional)
            email: New email (optional)
            password: New password (optional) - requires admin permission
            avatar_url: New avatar URL (optional) - legacy, use avatar_file_id
            avatar_file_id: UserFile ID for avatar (optional)
            header_image_url: New header image URL (optional) - legacy,
                use header_image_file_id
            header_image_file_id: UserFile ID for header image (optional).
                Must be a file you own or a global file. Clears the legacy
                header_image_url server-side.
            header_text: New header text (optional)
            card_image_url: New card image URL (optional) - legacy,
                use card_image_file_id
            card_image_file_id: UserFile ID for card image (optional).
                Must be a file you own or a global file. Clears the legacy
                card_image_url server-side.
            description: New description (optional)
            enabled: Enable/disable user (optional) - requires admin permission

        Returns:
            Dict with updated user profile data
        """
        json_data: Dict[str, Any] = {"user_id": user_id}
        if name is not None:
            json_data["name"] = name
        if email is not None:
            json_data["email"] = email
        if password is not None:
            json_data["password"] = password
        if avatar_url is not None:
            json_data["avatar_url"] = avatar_url
        if avatar_file_id is not None:
            json_data["avatar_file_id"] = avatar_file_id
        if header_image_url is not None:
            json_data["header_image_url"] = header_image_url
        if header_image_file_id is not None:
            json_data["header_image_file_id"] = header_image_file_id
        if header_text is not None:
            json_data["header_text"] = header_text
        if card_image_url is not None:
            json_data["card_image_url"] = card_image_url
        if card_image_file_id is not None:
            json_data["card_image_file_id"] = card_image_file_id
        if description is not None:
            json_data["description"] = description
        if enabled is not None:
            json_data["enabled"] = enabled
        return await self.client.request("PUT", "/user/update", json=json_data)

    async def get_status(self) -> Dict[str, Any]:
        """
        Get the current user's status information.

        Returns:
            Dict with user_id, username, status, manual_status, and last_activity
        """
        return await self.client.request("GET", "/user/status")

    async def set_status(self, status: Optional[str] = None) -> Dict[str, Any]:
        """
        Set the current user's manual status.

        Args:
            status: One of 'busy', 'dnd', 'invisible', or None to clear

        Returns:
            Dict with updated status information
        """
        return await self.client.request("PUT", "/user/status", json={"status": status})

    async def get_user_status(self, username: str) -> Dict[str, Any]:
        """
        Get another user's public status.

        Args:
            username: The username to get status for

        Returns:
            Dict with user_id, username, and status (public facing)
        """
        return await self.client.request("GET", f"/user/{username}/status")


class GroupAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def all(self) -> List[Dict[str, Any]]:
        """Gets all groups."""
        return await self.client.request("GET", "/group/all")

    async def create(
        self,
        group_name: str,
        description: Optional[str] = None,
        permissions: List[int] = [],
        add_creator_to_group: bool = False,
    ) -> Dict[str, Any]:
        """
        Creates a new group.
        """
        json_data = {
            "group_name": group_name,
            "permissions": permissions,
            "add_creator_to_group": add_creator_to_group,
        }
        if description is not None:
            json_data["description"] = description
        return await self.client.request("POST", "/group/", json=json_data)

    async def get(
        self,
        group_handle: Optional[Union[int, str]] = None,
    ) -> Dict[str, Any]:
        """
        Gets a group record given a handle.
        """
        params = {}
        if group_handle is not None:
            if isinstance(group_handle, int):
                params["group_id"] = group_handle
            if isinstance(group_handle, str):
                params["group_name"] = group_handle
        return await self.client.request("GET", "/group/", params=params)

    async def add_user(
        self,
        group_handle: Union[int, str],
        user_handle: Union[int, str],
        is_group_admin: bool = False,
    ) -> Dict[str, Any]:
        """
        Adds a user to a group.

        Args:
            group_handle: Group ID or name
            user_handle: User ID or username
            is_group_admin: Whether the user should be a group admin
        """
        if isinstance(group_handle, str):
            group_id = self.client.group.get(group_handle).id
        else:
            group_id = group_handle
        if isinstance(user_handle, str):
            user_id = self.client.user.get(user_handle).id
        else:
            user_id = user_handle
        json_data = {
            "group_id": group_id,
            "user_id": user_id,
            "is_group_admin": is_group_admin,
        }
        return await self.client.request("POST", "/group/user", json=json_data)

    async def set_user_admin(
        self,
        group_id: int,
        user_id: int,
        is_group_admin: bool,
    ) -> Dict[str, Any]:
        """
        Sets whether a user is a group admin.

        Args:
            group_id: Group ID
            user_id: User ID
            is_group_admin: Whether the user should be a group admin
        """
        json_data = {
            "group_id": group_id,
            "user_id": user_id,
            "is_group_admin": is_group_admin,
        }
        return await self.client.request("PUT", "/group/user/admin", json=json_data)

    async def set_description(
        self, group_name: str, description: str
    ) -> Dict[str, Any]:
        """
        Sets group description.
        """
        json_data = {"group_name": group_name, "description": description}
        return await self.client.request("PUT", "/group/desc", json=json_data)

    async def get_description(self, group_name: str) -> str:
        """
        Gets group description.
        - group_name: str
        """
        return await self.client.request(
            "GET", "/group/desc", params={"group_name": group_name}
        )

    async def add_permissions(
        self, group_id: int, permission_codes: List[int]
    ) -> List[Dict[str, Any]]:
        """
        Adds permissions to a group.
        """
        json_data = {"group_id": group_id, "permission_codes": permission_codes}
        return await self.client.request("POST", "/perms", json=json_data)

    async def get_permissions(self, group_id: int) -> List[int]:
        """
        Gets permissions for a group.
        - group_id: int
        """
        return await self.client.request(
            "GET", "/group/permissions", params={"group_id": group_id}
        )

    async def contains_user(self, group_id: int, user_id: int) -> bool:
        """
        Checks if group contains user.
        - group_id: int
        - user_id: int
        """
        return await self.client.request(
            "GET", "/group/contains", params={"group_id": group_id, "user_id": user_id}
        )

    async def get_users(self, group_id: int) -> List[int]:
        """
        Gets user IDs in a group.

        Args:
            group_id: Group ID

        Returns:
            List of user IDs
        """
        return await self.client.request(
            "GET", "/group/user", params={"group_id": group_id}
        )

    async def get_members(self, group_id: int) -> List[Dict[str, Any]]:
        """
        Gets group members with full info including is_group_admin status.

        Args:
            group_id: Group ID

        Returns:
            List of dicts with user_id, username, name, email, avatar_url, is_group_admin
        """
        return await self.client.request(
            "GET", "/group/members", params={"group_id": group_id}
        )

    async def remove_user(
        self,
        group_id: int,
        user_id: int,
    ) -> None:
        """
        Removes a user from a group.

        Args:
            group_id: Group ID
            user_id: User ID
        """
        json_data = {"group_id": group_id, "user_id": user_id}
        return await self.client.request("DELETE", "/group/user", json=json_data)


class PermsAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def get_user_perms(self, user_id: int) -> List[int]:
        """
        Gets permissions for a user.
        - user_id: int
        """
        return await self.client.request(
            "GET", "/perms/user", params={"user_id": user_id}
        )


class BankAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def transfer(
        self,
        from_account_id: int,
        to_account_id: int,
        amount: Decimal,
        currency_symbol: str,
    ) -> Dict[str, Any]:
        """
        Performs a bank transfer.
        """
        json_data = {
            "from_account_id": from_account_id,
            "to_account_id": to_account_id,
            "amount": str(amount),  # Convert Decimal to str for JSON
            "currency_symbol": currency_symbol,
        }
        return await self.client.request("POST", "/bank/transfer", json=json_data)

    async def balance(self, account_id: int, currency_symbol: str) -> Decimal:
        """
        Gets account balance.
        - account_id: int
        - currency_symbol: str
        """
        ret = await self.client.request(
            "GET",
            "/bank/balance",
            params={"account_id": account_id, "currency_symbol": currency_symbol},
        )
        return Decimal(ret)

    async def accounts(
        self, pattern: Optional[str] = None, current_user_only: bool = False
    ) -> List[int]:
        """
        Gets list of accounts.
        - pattern: Optional[str] = None
        - current_user_only: bool = False
        """
        params: Dict[str, Any] = {"current_user_only": current_user_only}
        if pattern is not None:
            params["pattern"] = pattern
        return await self.client.request("GET", "/bank/accounts", params=params)

    async def currencies(self) -> List[str]:
        """Gets list of currencies."""
        return await self.client.request("GET", "/bank/currencies")

    async def num_accounts(self) -> int:
        """Gets the total number of bank accounts."""
        return await self.client.request("GET", "/bank/accounts/count")

    async def allow_negative(
        self,
        account_name: str,
        currency_symbol: str,
        allow: bool,
        limit: Optional[Decimal] = Decimal("0"),
    ) -> Dict[str, Any]:
        """
        Allows negative balance for account.
        """
        json_data = {
            "account_name": account_name,
            "currency_symbol": currency_symbol,
            "allow": allow,
            "limit": str(limit),  # Convert Decimal to str
        }
        return await self.client.request(
            "PUT", "/bank/accounts/allow_negative", json=json_data
        )

    async def enable(self, account_id: int) -> Dict[str, Any]:
        """
        Enables an account.
        - account_id: int
        """
        return await self.client.request(
            "PUT", "/bank/accounts/enable", params={"account_id": account_id}
        )

    async def disable(self, account_id: int) -> Dict[str, Any]:
        """
        Disables an account.
        - account_id: int
        """
        return await self.client.request(
            "PUT", "/bank/accounts/disable", params={"account_id": account_id}
        )

    async def set_name(self, account_id: int, name: str) -> Dict[str, Any]:
        """
        Sets account name.
        - account_id: int
        - name: str
        """
        params = {"account_id": account_id, "name": name}
        return await self.client.request("PUT", "/bank/accounts/name", params=params)

    async def get_name(self, account_id: int) -> Optional[str]:
        """
        Gets account name.
        - account_id: int
        """
        return await self.client.request(
            "GET", "/bank/accounts/name", params={"account_id": account_id}
        )

    async def set_currency_description(
        self, currency_symbol: str, currency_desc: str
    ) -> Dict[str, Any]:
        """
        Sets currency description.
        """
        json_data = {"currency_symbol": currency_symbol, "currency_desc": currency_desc}
        return await self.client.request(
            "PUT", "/bank/currencies/description", json=json_data
        )

    async def get_currency_description(self, currency_symbol: str) -> str:
        """
        Gets currency description.
        - currency_symbol: str
        """
        return await self.client.request(
            "GET",
            "/bank/currencies/description",
            params={"currency_symbol": currency_symbol},
        )

    async def currency_symbol(self, currency_id: int) -> str:
        """
        Gets currency symbol by ID.
        - currency_id: int
        """
        return await self.client.request(
            "GET", "/bank/currencies/symbol", params={"currency_id": currency_id}
        )

    async def currency_id(self, currency_symbol: str) -> int:
        """
        Gets currency ID by symbol.
        - currency_symbol: str
        """
        return await self.client.request(
            "GET", "/bank/currencies/id", params={"currency_symbol": currency_symbol}
        )

    async def ledger(
        self, account_id: int, currency_symbol: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Gets ledger entries.
        - account_id: int
        - currency_symbol: Optional[str] = None
        """
        params: Dict[str, Any] = {"account_id": account_id}
        if currency_symbol is not None:
            params["currency_symbol"] = currency_symbol
        return await self.client.request("GET", "/bank/ledger", params=params)

    async def ledger_paginated(
        self,
        account_id: int,
        currency_symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order_desc: bool = True,
    ) -> Dict[str, Any]:
        """
        Gets paginated ledger entries.

        Args:
            account_id: The account ID to get ledger entries for
            currency_symbol: Optional currency filter
            limit: Maximum number of entries to return
            offset: Number of entries to skip (for pagination)
            order_desc: If True, return newest entries first (default True)

        Returns:
            Dict with entries, total_count, limit, offset
        """
        params: Dict[str, Any] = {
            "account_id": account_id,
            "limit": limit,
            "offset": offset,
            "order_desc": order_desc,
        }
        if currency_symbol is not None:
            params["currency_symbol"] = currency_symbol
        return await self.client.request("GET", "/bank/ledger/paginated", params=params)

    async def account(self, account_name: str) -> int:
        """
        Gets or creates account ID by name.
        - account_name: str
        """
        return await self.client.request(
            "GET", "/bank/account", params={"account_name": account_name}
        )

    async def currencies_details(self) -> List[Dict[str, Any]]:
        """
        Gets detailed information about all currencies including bank liabilities.
        """
        return await self.client.request("GET", "/bank/currencies/details")

    async def currency_details(self, currency_symbol: str) -> Dict[str, Any]:
        """
        Gets detailed information about a specific currency including bank liabilities.
        - currency_symbol: str
        """
        return await self.client.request(
            "GET", "/bank/currency/details", params={"currency_symbol": currency_symbol}
        )

    async def set_currency_max_issuance(
        self, currency_symbol: str, max_issuance: str
    ) -> None:
        """
        Sets the maximum amount of currency that can be issued.
        - currency_symbol: str
        - max_issuance: str (decimal as string)
        """
        json_data = {"currency_symbol": currency_symbol, "max_issuance": max_issuance}
        return await self.client.request(
            "PUT", "/bank/currency/max_issuance", json=json_data
        )

    async def set_currency_decimal_precision(
        self, currency_symbol: str, decimal_precision: int
    ) -> Dict[str, Any]:
        """
        Sets the display decimal precision for a currency.
        - currency_symbol: str
        - decimal_precision: int (0-18)
        """
        json_data = {
            "currency_symbol": currency_symbol,
            "decimal_precision": decimal_precision,
        }
        return await self.client.request(
            "PUT", "/bank/currency/decimal_precision", json=json_data
        )

    async def create_currency(
        self,
        symbol: str,
        description: str = "",
        max_issuance: str = "0",
        decimal_precision: int = 8,
    ) -> Dict[str, Any]:
        """
        Creates a new currency.
        - symbol: str
        - description: str
        - max_issuance: str (decimal as string)
        - decimal_precision: int (number of decimal places to display, 0-18)
        """
        json_data = {
            "symbol": symbol,
            "description": description,
            "max_issuance": max_issuance,
            "decimal_precision": decimal_precision,
        }
        return await self.client.request("POST", "/bank/currency", json=json_data)


class MarketAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def limit_order(
        self,
        account_id: int,
        currency_symbol: str,
        exchange_currency_symbol: str,
        amount: Decimal,
        exchange_amount: Decimal,
    ) -> Dict[str, Any]:
        """
        Adds a limit order.
        """
        json_data = {
            "account_id": account_id,
            "currency_symbol": currency_symbol,
            "exchange_currency_symbol": exchange_currency_symbol,
            "amount": str(amount),
            "exchange_amount": str(exchange_amount),
        }
        return await self.client.request("POST", "/market/limit_order", json=json_data)

    async def cancel_limit_order(self, order_id: int) -> Dict[str, Any]:
        """
        Cancels a limit order.
        - order_id: int
        """
        json_data = {"order_id": order_id}
        return await self.client.request(
            "POST", "/market/limit_order/cancel", json=json_data
        )

    async def last_price(self, symbol1: str, symbol2: str) -> Optional[str]:
        """
        Gets the last price for a pair.
        - symbol1: str
        - symbol2: str
        """
        return await self.client.request(
            "GET", "/market/last_price", params={"symbol1": symbol1, "symbol2": symbol2}
        )

    async def list_orders(
        self, account_id: int, currency_symbol: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Lists market orders for a user.
        - account_id: int
        - currency_symbol: Optional[str] = None
        """
        params: Dict[str, Any] = {"account_id": account_id}
        if currency_symbol is not None:
            params["currency_symbol"] = currency_symbol
        return await self.client.request("GET", "/market/orders", params=params)

    async def order_book(
        self, base_symbol: str, quote_symbol: str, limit: int = 50
    ) -> Dict[str, Any]:
        """
        Gets the order book for a trading pair.
        - base_symbol: str (e.g., 'BTC')
        - quote_symbol: str (e.g., 'USD')
        - limit: int = 50
        """
        params = {
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "limit": limit,
        }
        return await self.client.request("GET", "/market/order_book", params=params)

    async def order_book_binned(
        self, base_symbol: str, quote_symbol: str, num_bins: int = 20
    ) -> Dict[str, Any]:
        """
        Gets a binned (histogram) view of the order book for a trading pair.
        Aggregates orders into price bins to show liquidity distribution.
        - base_symbol: str (e.g., 'BTC')
        - quote_symbol: str (e.g., 'USD')
        - num_bins: int = 20 (number of histogram bins)
        """
        params = {
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "num_bins": num_bins,
        }
        return await self.client.request(
            "GET", "/market/order_book/binned", params=params
        )

    async def trades(
        self, base_symbol: str, quote_symbol: str, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Gets recent trades (exchange logs) for a trading pair.
        - base_symbol: str (e.g., 'BTC')
        - quote_symbol: str (e.g., 'USD')
        - limit: int = 100
        """
        params = {
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "limit": limit,
        }
        return await self.client.request("GET", "/market/trades", params=params)

    async def pairs(self) -> List[Dict[str, Any]]:
        """
        Gets all available trading pairs with their stats.
        """
        return await self.client.request("GET", "/market/pairs")

    async def market_order(
        self,
        account_id: int,
        side: str,
        base_symbol: str,
        quote_symbol: str,
        amount: Decimal,
        slippage_percent: Decimal = Decimal("1.0"),
    ) -> Dict[str, Any]:
        """
        Execute a market order that fills immediately at the best available price.

        Args:
            account_id: The account to trade from
            side: 'buy' to buy base currency, 'sell' to sell base currency
            base_symbol: The base currency (e.g., 'BTC' in BTC/USD)
            quote_symbol: The quote currency (e.g., 'USD' in BTC/USD)
            amount: Amount to trade:
                - For 'buy': Amount in quote currency to spend
                - For 'sell': Amount in base currency to sell
            slippage_percent: Maximum acceptable slippage from current best price (default 1%)

        Returns:
            Dict with order details and fill information
        """
        json_data = {
            "account_id": account_id,
            "side": side,
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "amount": str(amount),
            "slippage_percent": str(slippage_percent),
        }
        return await self.client.request("POST", "/market/market_order", json=json_data)

    async def volume_24h(self, base_symbol: str, quote_symbol: str) -> Dict[str, Any]:
        """
        Gets 24-hour trading volume for a trading pair.

        Args:
            base_symbol: The base currency (e.g., 'BTC')
            quote_symbol: The quote currency (e.g., 'USD')

        Returns:
            Dict with base_volume, quote_volume, trade_count, high, low
        """
        params = {"base_symbol": base_symbol, "quote_symbol": quote_symbol}
        return await self.client.request("GET", "/market/volume_24h", params=params)

    async def all_trades(self, limit: int = 100, offset: int = 0) -> Dict[str, Any]:
        """
        Gets all exchange logs (trade history) across ALL trading pairs.
        Requires MarketExchangeLogGet permission (admin).

        Args:
            limit: Maximum number of logs to return
            offset: Number of logs to skip (for pagination)

        Returns:
            Dict with entries, total_count, limit, offset
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request("GET", "/market/trades/all", params=params)

    async def price_change(
        self, base_symbol: str, quote_symbol: str, hours: int = 24
    ) -> Dict[str, Any]:
        """
        Gets price change percentage over a configurable time period.

        Args:
            base_symbol: The base currency (e.g., 'BTC')
            quote_symbol: The quote currency (e.g., 'USD')
            hours: Number of hours to look back (default 24)

        Returns:
            Dict with current_price, open_price, high, low, change_percent, hours
        """
        params = {
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "hours": hours,
        }
        return await self.client.request("GET", "/market/price_change", params=params)

    async def fee(self) -> str:
        """
        Gets the current market fee as a decimal string (e.g., "0.001" for 0.1%).
        """
        return await self.client.request("GET", "/market/fee")

    async def candlesticks(
        self,
        base_symbol: str,
        quote_symbol: str,
        interval: str = "1h",
        limit: int = 100,
    ) -> Dict[str, Any]:
        """
        Gets candlestick (OHLCV) data for a trading pair.

        Args:
            base_symbol: The base currency (e.g., 'BTC')
            quote_symbol: The quote currency (e.g., 'USD')
            interval: Candle interval (1m, 5m, 15m, 30m, 1h, 4h, 1d, 1w)
            limit: Maximum number of candles to return

        Returns:
            Dict with candles array, interval info, and metadata
        """
        params = {
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "interval": interval,
            "limit": limit,
        }
        return await self.client.request("GET", "/market/candlesticks", params=params)


class AuthAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def sessions(self, verified_only: bool = True) -> List[Dict[str, Any]]:
        """
        Gets authorized sessions.
        - verified_only: bool = True
        """
        return await self.client.request(
            "GET", "/auth/sessions", params={"verified_only": verified_only}
        )

    async def deactivate(self, session_uuid: str) -> Dict[str, Any]:
        """
        Deactivates a session by UUID.
        - session_uuid: str
        """
        return await self.client.request(
            "POST", "/auth/deactivate", json={"session_uuid": session_uuid}
        )


class GuestAPI:
    """Guest accounts: sign in with an Ed25519 device key, no password.

    The SDK carries no crypto library, so the caller signs: pass the device
    public key and a function that signs bytes with its private key. The
    signed bytes are :meth:`signed_message` of this instance's base URL (its
    ``https://<home domain>``, the OIDC issuer) and the challenge::

        key = Ed25519PrivateKey.generate()  # kept by the client
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        await client.guest.sign_in(public, key.sign, "https://tx.wtf")
    """

    CONTEXT = b"txwtf-guest-v1\0"

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    @staticmethod
    def b64url(data: bytes) -> str:
        import base64

        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    @classmethod
    def signed_message(cls, instance_url: str, challenge: str) -> bytes:
        """The bytes a guest signs: context, base URL, NUL, the challenge."""
        return (
            cls.CONTEXT
            + instance_url.encode("utf-8")
            + b"\0"
            + challenge.encode("ascii")
        )

    async def challenge(self) -> Dict[str, Any]:
        """``{challenge, expires_in}``: single use, good for 60 seconds."""
        return await self.client.request("POST", "/guest/challenge")

    async def login(
        self,
        device_key: str,
        challenge: str,
        signature: str,
        expire_delta: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Sign in with a signed challenge (both base64url). Returns a login
        response, as :meth:`UserAPI.login` does."""
        body: Dict[str, Any] = {
            "device_key": device_key,
            "challenge": challenge,
            "signature": signature,
        }
        if expire_delta is not None:
            body["expire_delta"] = expire_delta
        return await self.client.request("POST", "/guest/login", json=body)

    async def sign_in(
        self,
        device_key: bytes,
        sign: Callable[[bytes], Any],
        instance_url: Optional[str] = None,
        expire_delta: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fetch a challenge, sign it with ``sign`` and sign in; the token is
        set on the client. ``instance_url`` defaults to the client's base URL;
        pass the instance's own when the client reaches it by another."""
        issued = await self.challenge()
        message = self.signed_message(
            instance_url or self.client.base_url, issued["challenge"]
        )
        signature = sign(message)
        if asyncio.iscoroutine(signature) or isinstance(signature, asyncio.Future):
            signature = await signature
        response = await self.login(
            self.b64url(device_key),
            issued["challenge"],
            self.b64url(signature),
            expire_delta,
        )
        if "token" in response:
            self.client.set_token(response["token"])
        return response

    async def login_hub(
        self, client_id: str, expire_delta: Optional[int] = None
    ) -> Dict[str, Any]:
        """For a hub's service account (``GuestLoginAsHub``): a session for the
        guest keyed by the hub client ``client_id``. The client's own token is
        left as it is."""
        body: Dict[str, Any] = {"client_id": client_id}
        if expire_delta is not None:
            body["expire_delta"] = expire_delta
        return await self.client.request("POST", "/guest/login/hub", json=body)

    async def merge(
        self, guest_token: str, challenge: str, signature: str
    ) -> Dict[str, Any]:
        """Under an account's session: move the guest whose live session
        ``guest_token`` is into the account. The guest's device signs a fresh
        challenge (base64url), as for :meth:`login`. Returns what moved."""
        return await self.client.request(
            "POST",
            "/guest/merge",
            json={
                "guest_token": guest_token,
                "challenge": challenge,
                "signature": signature,
            },
        )

    async def merge_signed(
        self,
        guest_token: str,
        sign: Callable[[bytes], Any],
        instance_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """:meth:`merge`, fetching and signing the challenge with ``sign`` (the
        guest device's private key)."""
        issued = await self.challenge()
        signature = sign(
            self.signed_message(
                instance_url or self.client.base_url, issued["challenge"]
            )
        )
        if asyncio.iscoroutine(signature) or isinstance(signature, asyncio.Future):
            signature = await signature
        return await self.merge(
            guest_token, issued["challenge"], self.b64url(signature)
        )


class CallsAPI:
    """Calls: ring a conversation, answer, and get relay tokens.

    The media goes through the relay beside the instance (``relay_url``), end
    to end encrypted by the client; the token from :meth:`accept` or
    :meth:`token` admits this device to the call's room there. Ringing and
    the rest arrive as ``call.*`` events on the user's ``events.user.<id>``.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def config(self) -> Dict[str, Any]:
        """``{enabled, allow_anonymous, relay_url, max_members}``; no login."""
        return await self.client.request("GET", "/calls/config")

    async def keys(self) -> Dict[str, Any]:
        """The call-signing public keys, a JWK Set; no login."""
        return await self.client.request("GET", "/calls/keys")

    async def start(self, conversation_id: int, video: bool = False) -> Dict[str, Any]:
        """Start a call in a conversation (or get its live one) and ring it."""
        return await self.client.request(
            "POST", "/calls", json={"conversation_id": conversation_id, "video": video}
        )

    async def list(self, live: bool = False, limit: int = 50) -> Dict[str, Any]:
        """``{calls: [...]}``: live ones, or the most recent."""
        params: Dict[str, Any] = {"limit": limit}
        if live:
            params["live"] = 1
        return await self.client.request("GET", "/calls", params=params)

    async def get(self, call_id: str) -> Dict[str, Any]:
        return await self.client.request("GET", f"/calls/{quote(call_id)}")

    async def accept(
        self, call_id: str, device_key: str, media: str = "audio"
    ) -> Dict[str, Any]:
        """Accept on this device: ``{call, token, relay_url, expires}``.
        ``device_key`` is the device's key for the relay, base64url."""
        return await self.client.request(
            "POST",
            f"/calls/{quote(call_id)}/accept",
            json={"device_key": device_key, "media": media},
        )

    async def decline(self, call_id: str) -> Dict[str, Any]:
        return await self.client.request("POST", f"/calls/{quote(call_id)}/decline")

    async def leave(self, call_id: str) -> Dict[str, Any]:
        return await self.client.request("POST", f"/calls/{quote(call_id)}/leave")

    async def token(
        self, call_id: str, device_key: str, media: Optional[str] = None
    ) -> Dict[str, Any]:
        """A new token for a call this user is still in."""
        body: Dict[str, Any] = {"device_key": device_key}
        if media is not None:
            body["media"] = media
        return await self.client.request(
            "POST", f"/calls/{quote(call_id)}/token", json=body
        )

    async def policy(self) -> Dict[str, Any]:
        """This user's call and DM rules."""
        return await self.client.request("GET", "/calls/policy")

    async def set_policy(self, **changes: Any) -> Dict[str, Any]:
        """Set any of ``from`` (pass ``from_``), ``anonymous``,
        ``countries_mode``, ``countries``, ``in_call`` and ``dms``."""
        if "from_" in changes:
            changes["from"] = changes.pop("from_")
        return await self.client.request("PUT", "/calls/policy", json=changes)


class SiteAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def get_logo(self) -> str:
        """
        Gets the site logo URL.
        """
        return await self.client.request("GET", "/site/logo")

    async def set_logo(self, url: str) -> Dict[str, Any]:
        """
        Sets the site logo URL.
        - url: str
        """
        return await self.client.request("PUT", "/site/logo", json={"url": url})

    async def get_logo_small(self) -> str:
        """
        Gets the small site logo URL.
        """
        return await self.client.request("GET", "/site/logo/small")

    async def set_logo_small(self, url: str) -> Dict[str, Any]:
        """
        Sets the small site logo URL.
        - url: str
        """
        return await self.client.request("PUT", "/site/logo/small", json={"url": url})

    # Site Title
    async def get_title(self) -> str:
        """Gets the site title."""
        return await self.client.request("GET", "/site/title")

    async def set_title(self, title: str) -> Dict[str, Any]:
        """Sets the site title."""
        return await self.client.request("PUT", "/site/title", json={"title": title})

    # Site Description
    async def get_description(self) -> str:
        """Gets the site description."""
        return await self.client.request("GET", "/site/description")

    async def set_description(self, description: str) -> Dict[str, Any]:
        """Sets the site description."""
        return await self.client.request(
            "PUT", "/site/description", json={"description": description}
        )

    async def get_admin_group(self) -> str:
        """
        Gets the default admin group name.
        """
        return await self.client.request("GET", "/site/admin_group")

    async def set_admin_group(self, group_name: str) -> Dict[str, Any]:
        """
        Sets the default admin group name.
        - group_name: str
        """
        return await self.client.request(
            "PUT", "/site/admin_group", json={"group_name": group_name}
        )

    async def get_admin_group_description(self) -> str:
        """
        Gets the default admin group description.
        """
        return await self.client.request("GET", "/site/admin_group/description")

    async def set_admin_group_description(self, description: str) -> Dict[str, Any]:
        """
        Sets the default admin group description.
        - description: str
        """
        return await self.client.request(
            "PUT", "/site/admin_group/description", json={"description": description}
        )

    # Default Avatar
    async def get_default_avatar(self) -> str:
        """Gets the default avatar URL."""
        return await self.client.request("GET", "/site/default_avatar")

    async def set_default_avatar(self, url: str) -> Dict[str, Any]:
        """Sets the default avatar URL."""
        return await self.client.request(
            "PUT", "/site/default_avatar", json={"url": url}
        )

    # Default Card Image
    async def get_default_card_image(self) -> str:
        """Gets the default card image URL."""
        return await self.client.request("GET", "/site/default_card_image")

    async def set_default_card_image(self, url: str) -> Dict[str, Any]:
        """Sets the default card image URL."""
        return await self.client.request(
            "PUT", "/site/default_card_image", json={"url": url}
        )

    # Default Header Image
    async def get_default_header_image(self) -> str:
        """Gets the default header image URL."""
        return await self.client.request("GET", "/site/default_header_image")

    async def set_default_header_image(self, url: str) -> Dict[str, Any]:
        """Sets the default header image URL."""
        return await self.client.request(
            "PUT", "/site/default_header_image", json={"url": url}
        )

    # Password Special Symbols
    async def get_password_special_symbols(self) -> str:
        """Gets the password special symbols."""
        return await self.client.request("GET", "/site/password/special_symbols")

    async def set_password_special_symbols(self, symbols: str) -> Dict[str, Any]:
        """Sets the password special symbols."""
        return await self.client.request(
            "PUT", "/site/password/special_symbols", json={"symbols": symbols}
        )

    # Password Min Length
    async def get_password_min_length(self) -> int:
        """Gets the minimum password length."""
        return await self.client.request("GET", "/site/password/min_length")

    async def set_password_min_length(self, length: int) -> int:
        """Sets the minimum password length."""
        return await self.client.request(
            "PUT", "/site/password/min_length", json={"length": length}
        )

    # Password Max Length
    async def get_password_max_length(self) -> int:
        """Gets the maximum password length."""
        return await self.client.request("GET", "/site/password/max_length")

    async def set_password_max_length(self, length: int) -> int:
        """Sets the maximum password length."""
        return await self.client.request(
            "PUT", "/site/password/max_length", json={"length": length}
        )

    # Password Special Symbols Enabled
    async def get_password_special_symbols_enabled(self) -> int:
        """Gets whether password special symbols are required."""
        return await self.client.request(
            "GET", "/site/password/special_symbols_enabled"
        )

    async def set_password_special_symbols_enabled(self, enabled: int) -> int:
        """Sets whether password special symbols are required."""
        return await self.client.request(
            "PUT", "/site/password/special_symbols_enabled", json={"enabled": enabled}
        )

    # Password Min Length Enabled
    async def get_password_min_length_enabled(self) -> int:
        """Gets whether minimum password length is enforced."""
        return await self.client.request("GET", "/site/password/min_length_enabled")

    async def set_password_min_length_enabled(self, enabled: int) -> int:
        """Sets whether minimum password length is enforced."""
        return await self.client.request(
            "PUT", "/site/password/min_length_enabled", json={"enabled": enabled}
        )

    # Password Max Length Enabled
    async def get_password_max_length_enabled(self) -> int:
        """Gets whether maximum password length is enforced."""
        return await self.client.request("GET", "/site/password/max_length_enabled")

    async def set_password_max_length_enabled(self, enabled: int) -> int:
        """Sets whether maximum password length is enforced."""
        return await self.client.request(
            "PUT", "/site/password/max_length_enabled", json={"enabled": enabled}
        )

    # Password Digit Enabled
    async def get_password_digit_enabled(self) -> int:
        """Gets whether password digit is required."""
        return await self.client.request("GET", "/site/password/digit_enabled")

    async def set_password_digit_enabled(self, enabled: int) -> int:
        """Sets whether password digit is required."""
        return await self.client.request(
            "PUT", "/site/password/digit_enabled", json={"enabled": enabled}
        )

    # Password Upper Enabled
    async def get_password_upper_enabled(self) -> int:
        """Gets whether password uppercase is required."""
        return await self.client.request("GET", "/site/password/upper_enabled")

    async def set_password_upper_enabled(self, enabled: int) -> int:
        """Sets whether password uppercase is required."""
        return await self.client.request(
            "PUT", "/site/password/upper_enabled", json={"enabled": enabled}
        )

    # Password Lower Enabled
    async def get_password_lower_enabled(self) -> int:
        """Gets whether password lowercase is required."""
        return await self.client.request("GET", "/site/password/lower_enabled")

    async def set_password_lower_enabled(self, enabled: int) -> int:
        """Sets whether password lowercase is required."""
        return await self.client.request(
            "PUT", "/site/password/lower_enabled", json={"enabled": enabled}
        )

    # Default User Group
    async def get_default_user_group(self) -> str:
        """Gets the default user group name."""
        return await self.client.request("GET", "/site/default_user_group")

    async def set_default_user_group(self, group_name: str) -> Dict[str, Any]:
        """Sets the default user group name."""
        return await self.client.request(
            "PUT", "/site/default_user_group", json={"group_name": group_name}
        )

    # Default User Group Description
    async def get_default_user_group_description(self) -> str:
        """Gets the default user group description."""
        return await self.client.request("GET", "/site/default_user_group/description")

    async def set_default_user_group_description(
        self, description: str
    ) -> Dict[str, Any]:
        """Sets the default user group description."""
        return await self.client.request(
            "PUT",
            "/site/default_user_group/description",
            json={"description": description},
        )

    # Email Validate Deliverability
    async def get_email_validate_deliverability(self) -> int:
        """Gets whether email deliverability validation is enabled."""
        return await self.client.request("GET", "/site/email_validate_deliverability")

    async def set_email_validate_deliverability(self, enabled: int) -> int:
        """Sets whether email deliverability validation is enabled."""
        return await self.client.request(
            "PUT", "/site/email_validate_deliverability", json={"enabled": enabled}
        )

    # Generic Settings
    async def get_setting(
        self, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        """
        Gets an arbitrary site setting.
        Key can be dot-separated for nested settings (e.g., "groups.default_group").
        """
        params = {"key": key}
        if default is not None:
            params["default"] = default
        return await self.client.request("GET", "/site/setting", params=params)

    async def set_setting(self, key: str, value: str) -> Dict[str, Any]:
        """
        Sets an arbitrary site setting.
        Key can be dot-separated for nested settings (e.g., "groups.default_group").
        """
        return await self.client.request(
            "PUT", "/site/setting", json={"key": key, "value": value}
        )

    # System Timezone
    async def get_timezone(self) -> str:
        """Gets the system timezone setting."""
        return await self.client.request("GET", "/site/timezone")

    async def set_timezone(self, timezone: str) -> Dict[str, Any]:
        """Sets the system timezone setting."""
        return await self.client.request(
            "PUT", "/site/timezone", json={"timezone": timezone}
        )

    # ==================== Background Settings ====================

    async def get_background_settings(self) -> Dict[str, Any]:
        """
        Gets all background settings.

        Returns:
            Dictionary with keys: mode, webgl_type, attachment_id,
            attachment_fit, attachment_url
        """
        return await self.client.request("GET", "/site/background")

    async def get_background_mode(self) -> str:
        """
        Gets the background mode.

        Returns:
            One of 'webgl', 'attachment', or 'theme'
        """
        return await self.client.request("GET", "/site/background/mode")

    async def set_background_mode(self, mode: str) -> Dict[str, Any]:
        """
        Sets the background mode.

        Args:
            mode: One of 'webgl', 'attachment', or 'theme'

        Returns:
            Response with url field containing the mode
        """
        return await self.client.request(
            "PUT", "/site/background/mode", json={"mode": mode}
        )

    async def get_background_webgl_type(self) -> str:
        """
        Gets the WebGL background type.

        Returns:
            WebGL type string (e.g., 'earth')
        """
        return await self.client.request("GET", "/site/background/webgl/type")

    async def set_background_webgl_type(self, webgl_type: str) -> Dict[str, Any]:
        """
        Sets the WebGL background type.

        Args:
            webgl_type: WebGL type string (e.g., 'earth')

        Returns:
            Response with url field containing the type
        """
        return await self.client.request(
            "PUT", "/site/background/webgl/type", json={"type": webgl_type}
        )

    async def get_background_attachment_id(self) -> Optional[int]:
        """
        Gets the background attachment UserFile ID.

        Returns:
            UserFile ID or None if not set
        """
        return await self.client.request("GET", "/site/background/attachment/id")

    async def set_background_attachment_id(
        self, attachment_id: Optional[int]
    ) -> Dict[str, Any]:
        """
        Sets the background attachment UserFile ID.

        Args:
            attachment_id: UserFile ID, or None to clear

        Returns:
            Response message
        """
        return await self.client.request(
            "PUT",
            "/site/background/attachment/id",
            json={"attachment_id": attachment_id},
        )

    async def get_background_attachment_fit(self) -> str:
        """
        Gets the background attachment fit mode.

        Returns:
            One of 'fill', 'cover', 'contain', or 'tile'
        """
        return await self.client.request("GET", "/site/background/attachment/fit")

    async def set_background_attachment_fit(self, fit: str) -> Dict[str, Any]:
        """
        Sets the background attachment fit mode.

        Args:
            fit: One of 'fill', 'cover', 'contain', or 'tile'

        Returns:
            Response with url field containing the fit mode
        """
        return await self.client.request(
            "PUT", "/site/background/attachment/fit", json={"fit": fit}
        )

    # ==================== User Preferences ====================

    async def get_preferences(self) -> Dict[str, str]:
        """
        Gets all preferences for the current user.

        Returns:
            Dictionary of preference key -> value
        """
        return await self.client.request("GET", "/site/preferences")

    async def get_preference(
        self, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        """
        Gets a specific preference for the current user.

        Args:
            key: Preference key
            default: Default value if preference not set

        Returns:
            Preference value, or default if not set
        """
        params = {}
        if default is not None:
            params["default"] = default
        return await self.client.request(
            "GET", f"/site/preferences/{key}", params=params
        )

    async def set_preference(self, key: str, value: str) -> Dict[str, Any]:
        """
        Sets a preference for the current user.

        Args:
            key: Preference key
            value: Preference value

        Returns:
            Response message
        """
        return await self.client.request(
            "PUT", f"/site/preferences/{key}", json={"value": value}
        )

    async def delete_preference(self, key: str) -> Dict[str, Any]:
        """
        Deletes a preference for the current user (reverts to site default).

        Args:
            key: Preference key

        Returns:
            Response message
        """
        return await self.client.request("DELETE", f"/site/preferences/{key}")

    async def get_effective_preference(
        self, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        """
        Gets the resolved (effective) value of a preference by checking a cascading hierarchy.

        The resolution order is:
        1. User Preference (highest priority) - Value set by this specific user
        2. Site-Wide Setting - Global default configured by administrators
        3. Request Default - Fallback value provided in this call

        This is useful for settings that can be customized per-user but have
        sensible site-wide defaults (e.g., theme, timezone, notification preferences).

        Args:
            key: Setting key (must be a valid identifier: letters, numbers, underscores)
            default: Default value if neither user preference nor site setting exists

        Returns:
            The resolved setting value from the highest-priority source that has a value,
            or None if no value exists at any level and no default was provided.

        Example:
            # Get user's theme, falling back to site default, then to 'light'
            theme = await site.get_effective_preference('theme', default='light')
        """
        params = {}
        if default is not None:
            params["default"] = default
        return await self.client.request(
            "GET", f"/site/preferences/{key}/effective", params=params
        )

    async def get_resolved_preference(
        self, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        """
        Alias for get_effective_preference() with clearer naming.

        See get_effective_preference() for full documentation.
        """
        return await self.get_effective_preference(key, default)

    # ==================== Storage Configuration ====================

    async def get_storage_config(self) -> Dict[str, Any]:
        """
        Gets storage configuration info.

        Returns:
            Dictionary containing:
            - max_file_size: Maximum file upload size in bytes
            - allowed_mime_types: List of allowed MIME types for uploads
        """
        return await self.client.request("GET", "/site/storage/config")


class SearchAPI:
    """Unified search (local categories + optional federated fan-out)."""

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def search(
        self,
        q: str,
        categories: Optional[str] = None,
        scope: str = "all",
        owner_user_id: Optional[int] = None,
        owner_group_id: Optional[int] = None,
        visibility: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        sort: str = "relevance",
        limit: int = 10,
        offset: int = 0,
        autocomplete: bool = False,
        federated: bool = False,
    ) -> Dict[str, Any]:
        """Run a unified search across local categories.

        Args:
            q: Search term (min 2 chars).
            categories: Comma-separated categories to search (default: all).
            scope: ``all`` | ``mine`` | ``user:<id>`` | ``group:<id>``.
            owner_user_id: Narrow to a specific owning user (never broadens).
            owner_group_id: Narrow to a specific owning group (never broadens).
            visibility: Restrict posts to a visibility level.
            date_from: ISO 8601 lower bound on creation time.
            date_to: ISO 8601 upper bound on creation time.
            sort: ``relevance`` | ``recent`` | ``popular``.
            limit: Max results per category (hard cap 50).
            offset: Pagination offset applied per category.
            autocomplete: Lightweight typeahead suggestions.
            federated: Also fan out to trusted federated peers.

        Returns:
            ``{"query", "results": {category: {items, total}}, "scope", ...}``.
        """
        params: Dict[str, Any] = {
            "q": q,
            "scope": scope,
            "sort": sort,
            "limit": limit,
            "offset": offset,
            "autocomplete": autocomplete,
            "federated": federated,
        }
        if categories is not None:
            params["categories"] = categories
        if owner_user_id is not None:
            params["owner_user_id"] = owner_user_id
        if owner_group_id is not None:
            params["owner_group_id"] = owner_group_id
        if visibility is not None:
            params["visibility"] = visibility
        if date_from is not None:
            params["date_from"] = date_from
        if date_to is not None:
            params["date_to"] = date_to
        return await self.client.request("GET", "/search/search", params=params)


class LogsAPI:
    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def get(
        self,
        user_id: Optional[int] = None,
        event_code: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        order_desc: bool = True,
    ) -> SystemLogResponse:
        """
        Gets system log entries with pagination.

        Args:
            user_id: Optional user ID to filter by
            event_code: Optional event code to filter by
            limit: Maximum number of entries to return (default 50)
            offset: Number of entries to skip (default 0)
            order_desc: Whether to order by newest first (default True)

        Returns:
            SystemLogResponse with entries, total_count, limit, and offset
        """
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "order_desc": order_desc,
        }
        if user_id is not None:
            params["user_id"] = user_id
        if event_code is not None:
            params["event_code"] = event_code
        data = await self.client.request("GET", "/logs/", params=params)
        return SystemLogResponse.from_dict(data)


class LoanAPI:
    """
    Client API for loan operations.

    Provides methods for:
    - Creating and managing loan offers (as lender)
    - Accepting loan offers (as borrower)
    - Making payments on loans
    - Viewing loan details and history
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # =========================================================================
    # Loan Offer Operations
    # =========================================================================

    async def create_offer(
        self,
        currency_symbol: str,
        principal_amount: Decimal,
        interest_rate: Decimal,
        term_days: int,
        interest_type: int = 1,
        compound_period_days: int = 30,
        min_collateral_amount: Decimal = Decimal("0"),
        collateral_currency_symbol: Optional[str] = None,
        description: str = "",
        expires_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Create a loan offer as a lender.

        Args:
            currency_symbol: Currency to lend
            principal_amount: Amount to lend
            interest_rate: Annual interest rate as decimal (0.05 = 5%)
            term_days: Loan duration in days
            interest_type: 1=SIMPLE, 2=COMPOUND
            compound_period_days: For compound interest, days between compounding
            min_collateral_amount: Minimum collateral in collateral currency units
            collateral_currency_symbol: Required currency for collateral
            description: Optional description
            expires_at: ISO format datetime when offer expires

        Returns:
            LoanOfferResponse dict
        """
        json_data = {
            "currency_symbol": currency_symbol,
            "principal_amount": str(principal_amount),
            "interest_rate": str(interest_rate),
            "term_days": term_days,
            "interest_type": interest_type,
            "compound_period_days": compound_period_days,
            "min_collateral_amount": str(min_collateral_amount),
            "description": description,
        }
        if collateral_currency_symbol:
            json_data["collateral_currency_symbol"] = collateral_currency_symbol
        if expires_at:
            json_data["expires_at"] = expires_at
        return await self.client.request("POST", "/loan/offer", json=json_data)

    async def cancel_offer(self, offer_id: int) -> Dict[str, Any]:
        """
        Cancel a loan offer.

        Args:
            offer_id: ID of the offer to cancel

        Returns:
            LoanOfferResponse dict
        """
        return await self.client.request(
            "DELETE", "/loan/offer", json={"offer_id": offer_id}
        )

    async def list_offers(
        self,
        currency_symbol: Optional[str] = None,
        lender_user_id: Optional[int] = None,
        status: Optional[int] = 1,
        min_principal: Optional[Decimal] = None,
        max_principal: Optional[Decimal] = None,
        max_interest_rate: Optional[Decimal] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        List available loan offers.

        Args:
            currency_symbol: Filter by currency
            lender_user_id: Filter by lender
            status: Filter by status (1=OPEN, 2=ACCEPTED, 3=CANCELLED, 4=EXPIRED)
            min_principal: Minimum principal amount
            max_principal: Maximum principal amount
            max_interest_rate: Maximum interest rate
            limit: Max results
            offset: Pagination offset

        Returns:
            List of LoanOfferResponse dicts
        """
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if currency_symbol:
            params["currency_symbol"] = currency_symbol
        if lender_user_id is not None:
            params["lender_user_id"] = lender_user_id
        if status is not None:
            params["status"] = status
        if min_principal is not None:
            params["min_principal"] = str(min_principal)
        if max_principal is not None:
            params["max_principal"] = str(max_principal)
        if max_interest_rate is not None:
            params["max_interest_rate"] = str(max_interest_rate)
        return await self.client.request("GET", "/loan/offers", params=params)

    # =========================================================================
    # Loan Acceptance and Management
    # =========================================================================

    async def accept_offer(
        self,
        offer_id: int,
        collateral_amount: Optional[Decimal] = None,
    ) -> Dict[str, Any]:
        """
        Accept a loan offer as a borrower.

        Args:
            offer_id: ID of the offer to accept
            collateral_amount: Amount of collateral to provide

        Returns:
            LoanResponse dict
        """
        json_data: Dict[str, Any] = {"offer_id": offer_id}
        if collateral_amount is not None:
            json_data["collateral_amount"] = str(collateral_amount)
        return await self.client.request("POST", "/loan/accept", json=json_data)

    async def get_loan(self, loan_id: int) -> Dict[str, Any]:
        """
        Get a loan by ID.

        Args:
            loan_id: ID of the loan

        Returns:
            LoanResponse dict
        """
        return await self.client.request("GET", "/loan/", params={"loan_id": loan_id})

    async def list_loans(
        self,
        borrower_user_id: Optional[int] = None,
        lender_user_id: Optional[int] = None,
        status: Optional[int] = None,
        currency_symbol: Optional[str] = None,
        current_user_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        List loans with optional filters.

        Args:
            borrower_user_id: Filter by borrower
            lender_user_id: Filter by lender
            status: Filter by status (1=PENDING, 2=ACTIVE, 3=PAID_OFF, 4=DEFAULTED, 5=CANCELLED)
            currency_symbol: Filter by currency
            current_user_only: Only show loans where current user is participant
            limit: Max results
            offset: Pagination offset

        Returns:
            List of LoanResponse dicts
        """
        params: Dict[str, Any] = {
            "current_user_only": current_user_only,
            "limit": limit,
            "offset": offset,
        }
        if borrower_user_id is not None:
            params["borrower_user_id"] = borrower_user_id
        if lender_user_id is not None:
            params["lender_user_id"] = lender_user_id
        if status is not None:
            params["status"] = status
        if currency_symbol:
            params["currency_symbol"] = currency_symbol
        return await self.client.request("GET", "/loan/list", params=params)

    # =========================================================================
    # Loan Payments
    # =========================================================================

    async def make_payment(self, loan_id: int, amount: Decimal) -> Dict[str, Any]:
        """
        Make a payment on a loan.

        Args:
            loan_id: ID of the loan
            amount: Payment amount

        Returns:
            LoanPaymentResponse dict
        """
        json_data = {"loan_id": loan_id, "amount": str(amount)}
        return await self.client.request("POST", "/loan/payment", json=json_data)

    async def get_summary(self, loan_id: int) -> Dict[str, Any]:
        """
        Get detailed loan summary including payment history.

        Args:
            loan_id: ID of the loan

        Returns:
            LoanSummaryResponse dict
        """
        return await self.client.request(
            "GET", "/loan/summary", params={"loan_id": loan_id}
        )

    # =========================================================================
    # Loan Forgiveness and Defaults
    # =========================================================================

    async def forgive(self, loan_id: int) -> Dict[str, Any]:
        """
        Forgive a loan (lender action).

        This marks the loan as paid off and returns collateral to borrower.

        Args:
            loan_id: ID of the loan to forgive

        Returns:
            LoanResponse dict
        """
        return await self.client.request(
            "POST", "/loan/forgive", json={"loan_id": loan_id}
        )

    async def process_defaults(self) -> List[Dict[str, Any]]:
        """
        Process loan defaults (admin action).

        Checks for overdue loans and marks them as defaulted,
        transferring collateral to lenders.

        Returns:
            List of newly defaulted LoanResponse dicts
        """
        return await self.client.request("POST", "/loan/process_defaults")


class StatsAPI:
    """Stats API - statistics and analytics endpoints."""

    def __init__(self, client: "TxwtfClient"):
        self.client = client

    async def exchange(self, hours: int = 24) -> Dict[str, Any]:
        """
        Get exchange statistics.

        Requires StatsExchangeView permission.

        Args:
            hours: Number of hours to look back for statistics (default 24)

        Returns:
            ExchangeStats dict with exchange activity statistics
        """
        return await self.client.request(
            "GET", "/stats/exchange", params={"hours": hours}
        )

    async def transfer(self, hours: int = 24) -> Dict[str, Any]:
        """
        Get transfer statistics.

        Requires StatsTransferView permission.

        Args:
            hours: Number of hours to look back for statistics (default 24)

        Returns:
            TransferStats dict with transfer activity statistics
        """
        return await self.client.request(
            "GET", "/stats/transfer", params={"hours": hours}
        )

    async def api(self, hours: int = 24) -> Dict[str, Any]:
        """
        Get API usage statistics.

        Requires StatsApiView permission.

        Args:
            hours: Number of hours to look back for statistics (default 24)

        Returns:
            ApiStats dict with API usage statistics
        """
        return await self.client.request("GET", "/stats/api", params={"hours": hours})

    async def user(self, hours: int = 24) -> Dict[str, Any]:
        """
        Get user activity statistics.

        Requires StatsUserView permission.

        Args:
            hours: Number of hours to look back for statistics (default 24)

        Returns:
            UserStats dict with user activity statistics
        """
        return await self.client.request("GET", "/stats/user", params={"hours": hours})

    async def user_detail(self, user_id: int, hours: int = 24) -> Dict[str, Any]:
        """
        Get detailed statistics for a specific user.

        Requires StatsUserView permission.

        Args:
            user_id: ID of the user to get statistics for
            hours: Number of hours to look back for statistics (default 24)

        Returns:
            UserDetailStats dict with detailed user statistics
        """
        return await self.client.request(
            "GET", f"/stats/user/{user_id}", params={"hours": hours}
        )


class TrafficAPI:
    """Traffic analytics admin API (/admin/traffic/).

    live, series and top require StatsTrafficView; the country policy needs
    TrafficCountryPolicyGet and TrafficCountryPolicySet. public needs no login;
    its settings need TrafficPublicStatsGet and TrafficPublicStatsSet.
    """

    def __init__(self, client: "TxwtfClient"):
        self.client = client

    async def live(self) -> Dict[str, Any]:
        """
        The last complete minute of traffic, summed across nodes.

        Returns:
            Rates per second, requests by status class, latency (average,
            peak, p50, p95, p99), logins, refusals, WebSocket sessions,
            requests by client family, live connections (total and per node)
            and logged-in sessions.
        """
        return await self.client.request("GET", "/admin/traffic/live")

    async def series(
        self,
        name: str,
        start: Optional[str] = None,
        end: Optional[str] = None,
        step: str = "auto",
        labels: Optional[Dict[str, str]] = None,
        group_by: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        One traffic series over a range, summed across nodes.

        Args:
            name: Series name (requests, requests.geo, clients, logins,
                refusals, ws.sessions, ws.messages, bytes.in, bytes.out,
                latency_ms, federation.activities, sessions.active,
                federation.peers.live, connections.live)
            start: ISO 8601 start (default an hour before end)
            end: ISO 8601 end (default now)
            step: 10s, 1m, 1h, 1d, or auto (the tier that fits the range;
                at most 5000 points)
            labels: Keep only points with these label values
            group_by: Labels to keep apart; the others are summed

        Returns:
            {name, kind, step, start, end, points: [{t, labels, value,
            count, sum, min, max}]}; latency_ms points add p50, p95, p99
            and hist, and a connections.live point's max is its peak.
        """
        params: Dict[str, Any] = {"name": name, "step": step}
        if start is not None:
            params["from"] = start
        if end is not None:
            params["to"] = end
        if labels:
            params["labels"] = ",".join(f"{k}={v}" for k, v in labels.items())
        if group_by:
            params["group_by"] = ",".join(group_by)
        return await self.client.request("GET", "/admin/traffic/series", params=params)

    async def top(
        self,
        by: str,
        hours: int = 24,
        limit: int = 10,
        labels: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """
        The label values with the most events over the last hours.

        Args:
            by: group, country, region, client, status_class, refusal_reason or
                login_method
            hours: How far back to look (default 24)
            limit: How many entries (default 10, at most 100)
            labels: Count only events with these values of the ranked
                series' other labels (e.g. {"country": "US"} for region)

        Returns:
            {by, hours, start, end, total, entries: [{value, count, share}]}
        """
        params: Dict[str, Any] = {"by": by, "hours": hours, "limit": limit}
        if labels:
            params["labels"] = ",".join(f"{k}={v}" for k, v in labels.items())
        return await self.client.request("GET", "/admin/traffic/top", params=params)

    async def get_country_policy(self) -> Dict[str, Any]:
        """The country deny/allow policy."""
        return await self.client.request("GET", "/admin/traffic/country-policy")

    async def set_country_policy(self, **policy: Any) -> Dict[str, Any]:
        """
        Replace the country deny/allow policy.

        Args:
            mode: off, deny or allow
            countries: ISO 3166-1 alpha-2 codes
            admit_unknown, exempt_federation, exempt_backchannel: bools
            exempt_users: usernames of exempt accounts
        """
        return await self.client.request(
            "PUT", "/admin/traffic/country-policy", json=policy
        )

    async def public(self) -> Dict[str, Any]:
        """
        The public traffic figures (/stats/public); no login needed.

        Returns:
            {generated_at, cache_seconds, sections, rates, live, countries,
            daily}; a hidden section is None. Raises a 404 error when an
            admin has turned them off.
        """
        return await self.client.request("GET", "/stats/public")

    async def get_public_config(self) -> Dict[str, Any]:
        """What /stats/public shows (needs TrafficPublicStatsGet)."""
        return await self.client.request("GET", "/admin/traffic/public")

    async def set_public_config(self, **config: Any) -> Dict[str, Any]:
        """
        Replace what /stats/public shows (needs TrafficPublicStatsSet).

        Args:
            enabled: serve /stats/public at all
            hidden_sections: rates, live, countries and/or daily
            min_clients: distinct clients a country needs to be listed
            max_countries: countries listed per window
        """
        return await self.client.request("PUT", "/admin/traffic/public", json=config)


class RetentionAPI:
    """Data Retention API - manage data retention policies and export data."""

    def __init__(self, client: "TxwtfClient"):
        self.client = client

    async def get_settings(self) -> Dict[str, Any]:
        """
        Get all data retention policy settings.

        Requires DataRetentionGet permission.

        Returns:
            Dict mapping data_type to {"days": int, "enabled": bool}
        """
        return await self.client.request("GET", "/retention/settings")

    async def get_setting(self, data_type: str) -> Dict[str, Any]:
        """
        Get retention policy for a specific data type.

        Requires DataRetentionGet permission.

        Args:
            data_type: One of request_logs, system_logs, exchange_logs,
                      ledger_entries, cached_stats, candlesticks

        Returns:
            Dict with data_type, days, enabled
        """
        return await self.client.request("GET", f"/retention/settings/{data_type}")

    async def set_setting(
        self, data_type: str, days: int = None, enabled: bool = None
    ) -> Dict[str, Any]:
        """
        Set retention policy for a specific data type.

        Requires DataRetentionSet permission.

        Args:
            data_type: One of request_logs, system_logs, exchange_logs,
                      ledger_entries, cached_stats, candlesticks
            days: Optional retention period in days (minimum 1)
            enabled: Optional flag to enable/disable retention for this type

        Returns:
            Updated setting dict with data_type, days, enabled
        """
        payload = {"data_type": data_type}
        if days is not None:
            payload["days"] = days
        if enabled is not None:
            payload["enabled"] = enabled
        return await self.client.request(
            "PUT", f"/retention/settings/{data_type}", json=payload
        )

    async def get_stats(self) -> Dict[str, Any]:
        """
        Get statistics about data affected by retention policies.

        Requires DataRetentionGet permission.

        Returns:
            Dict mapping data_type to stats including record counts
        """
        return await self.client.request("GET", "/retention/stats")

    async def purge(self, data_type: str, dry_run: bool = False) -> Dict[str, Any]:
        """
        Purge old data for a specific data type.

        Requires DataRetentionPurge permission.

        Args:
            data_type: Data type to purge
            dry_run: If True, only report what would be deleted

        Returns:
            Purge result with records_deleted count
        """
        return await self.client.request(
            "POST", f"/retention/purge/{data_type}", params={"dry_run": dry_run}
        )

    async def purge_all(self, dry_run: bool = False) -> Dict[str, Any]:
        """
        Purge old data for all data types.

        Requires DataRetentionPurge permission.

        Args:
            dry_run: If True, only report what would be deleted

        Returns:
            Dict mapping data_type to purge results
        """
        return await self.client.request(
            "POST", "/retention/purge", params={"dry_run": dry_run}
        )

    async def export(
        self,
        data_type: str,
        start_date: str = None,
        end_date: str = None,
        format: str = "json",
        limit: int = 10000,
    ) -> bytes:
        """
        Export data for archival or analysis.

        Requires DataRetentionExport permission.

        Args:
            data_type: Data type to export
            start_date: Optional start date (ISO format)
            end_date: Optional end date (ISO format)
            format: Export format ('json' or 'csv')
            limit: Maximum records to export (default 10000)

        Returns:
            Raw content bytes (JSON or CSV)
        """
        params = {"format": format, "limit": limit}
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date

        # Use raw request to get bytes
        response = await self.client.client.get(
            f"/retention/export/{data_type}",
            params=params,
            headers={"Authorization": f"Bearer {self.client.token}"},
        )
        response.raise_for_status()
        return response.content

    async def get_types(self) -> List[str]:
        """
        Get list of data types that can have retention policies.

        Requires DataRetentionGet permission.

        Returns:
            List of data type names
        """
        return await self.client.request("GET", "/retention/types")

    # -- Content retention (federation-aware public/peer/private) ----------
    async def get_content_policy(self) -> Dict[str, Any]:
        """Return the local public retention policy plus every configured
        per-peer policy.

        Requires ContentRetentionGet permission.

        Returns:
            ``{"local": {...}, "peers": [...]}``.
        """
        return await self.client.request("GET", "/admin/retention/content")

    async def set_local_content_policy(
        self,
        public_post_days: Optional[int] = None,
        public_media_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Update the site-wide local public content retention policy.

        Requires ContentRetentionSet permission. Days are integers; ``0``
        disables retention for that content class.
        """
        body: Dict[str, Any] = {}
        if public_post_days is not None:
            body["public_post_days"] = public_post_days
        if public_media_days is not None:
            body["public_media_days"] = public_media_days
        return await self.client.request(
            "PUT", "/admin/retention/content/local", json=body
        )

    async def get_peer_content_policy(self, domain: str) -> Dict[str, Any]:
        """Return the retention policy for content cached from ``domain``.

        Requires ContentRetentionGet permission.
        """
        return await self.client.request(
            "GET", f"/admin/retention/content/peer/{domain}"
        )

    async def set_peer_content_policy(
        self,
        domain: str,
        message_days: Optional[int] = None,
        media_days: Optional[int] = None,
        object_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Update the retention policy for content cached from ``domain``.

        Requires ContentRetentionSet permission.
        """
        body: Dict[str, Any] = {}
        if message_days is not None:
            body["message_days"] = message_days
        if media_days is not None:
            body["media_days"] = media_days
        if object_days is not None:
            body["object_days"] = object_days
        return await self.client.request(
            "PUT", f"/admin/retention/content/peer/{domain}", json=body
        )

    async def sweep_content(self) -> Dict[str, Any]:
        """Run every content-retention sweep immediately (admin).

        Requires ContentRetentionSet permission.
        """
        return await self.client.request("POST", "/admin/retention/content/sweep")

    async def get_private_content_policy(self) -> Dict[str, Any]:
        """Return the caller's private (non-public) content retention policy.

        Requires ContentRetentionGetSelf permission.
        """
        return await self.client.request("GET", "/user/retention/private")

    async def set_private_content_policy(
        self,
        post_days: Optional[int] = None,
        media_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Update the caller's private (non-public) content retention policy.

        Requires ContentRetentionSetSelf permission.
        """
        body: Dict[str, Any] = {}
        if post_days is not None:
            body["post_days"] = post_days
        if media_days is not None:
            body["media_days"] = media_days
        return await self.client.request("PUT", "/user/retention/private", json=body)


class SocialAPI:
    """API client for social media operations (posts, follows, DMs, timelines)."""

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # =========================================================================
    # Post Operations
    # =========================================================================

    async def create_post(
        self,
        content: str,
        visibility: str = "public",
        reply_to_id: Optional[int] = None,
        repost_id: Optional[int] = None,
        visible_to_group_id: Optional[int] = None,
        attachment_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Create a new post.

        Args:
            content: Post content (markdown supported)
            visibility: public, followers, group, private, unlisted
            reply_to_id: ID of post being replied to
            repost_id: ID of post being reposted
            visible_to_group_id: Group ID for group visibility
            attachment_ids: List of file attachment IDs

        Returns:
            The created post
        """
        payload: Dict[str, Any] = {
            "content": content,
            "visibility": visibility,
        }
        if reply_to_id is not None:
            payload["reply_to_id"] = reply_to_id
        if repost_id is not None:
            payload["repost_id"] = repost_id
        if visible_to_group_id is not None:
            payload["visible_to_group_id"] = visible_to_group_id
        if attachment_ids is not None:
            payload["attachment_ids"] = attachment_ids
        return await self.client.request("POST", "/social/posts", json=payload)

    async def get_post(
        self,
        post_id: int,
        record_view: bool = True,
    ) -> Dict[str, Any]:
        """
        Get a post by ID.

        Args:
            post_id: ID of the post
            record_view: Whether to record this as a view (default True)

        Returns:
            The post with author info and reactions
        """
        params = {"record_view": record_view}
        return await self.client.request(
            "GET", f"/social/posts/{post_id}", params=params
        )

    async def update_post(
        self,
        post_id: int,
        content: str,
    ) -> Dict[str, Any]:
        """
        Update a post's content.

        Args:
            post_id: ID of the post
            content: New content

        Returns:
            The updated post
        """
        payload = {"content": content}
        return await self.client.request(
            "PUT", f"/social/posts/{post_id}", json=payload
        )

    async def delete_post(
        self,
        post_id: int,
    ) -> Dict[str, Any]:
        """
        Delete a post (soft delete).

        Args:
            post_id: ID of the post

        Returns:
            Confirmation message
        """
        return await self.client.request("DELETE", f"/social/posts/{post_id}")

    async def get_thread(
        self,
        post_id: int,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Get the full thread of replies for a post.

        Args:
            post_id: ID of the root post
            limit: Maximum number of posts (default 100)

        Returns:
            List of posts in the thread
        """
        params = {"limit": limit}
        return await self.client.request(
            "GET", f"/social/posts/{post_id}/thread", params=params
        )

    # =========================================================================
    # Reaction Operations
    # =========================================================================

    async def add_reaction(
        self,
        post_id: int,
        emoji: str = "heart",
    ) -> Dict[str, Any]:
        """
        Add a reaction (like) to a post.

        Args:
            post_id: ID of the post
            emoji: Emoji name (default "heart")

        Returns:
            Confirmation message
        """
        payload = {"emoji": emoji}
        return await self.client.request(
            "POST", f"/social/posts/{post_id}/reactions", json=payload
        )

    async def remove_reaction(
        self,
        post_id: int,
        emoji: str = "heart",
    ) -> Dict[str, Any]:
        """
        Remove a reaction from a post.

        Args:
            post_id: ID of the post
            emoji: Emoji name (default "heart")

        Returns:
            Confirmation with removed status
        """
        params = {"emoji": emoji}
        return await self.client.request(
            "DELETE", f"/social/posts/{post_id}/reactions", params=params
        )

    async def get_reactions(
        self,
        post_id: int,
    ) -> List[Dict[str, Any]]:
        """
        Get reactions on a post.

        Args:
            post_id: ID of the post

        Returns:
            List of reaction summaries grouped by emoji
        """
        return await self.client.request("GET", f"/social/posts/{post_id}/reactions")

    # =========================================================================
    # Timeline Operations
    # =========================================================================

    async def get_home_timeline(
        self,
        limit: int = 50,
        before_id: Optional[int] = None,
        after_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Get the home ("Following") timeline.

        Following-only: posts from accounts the caller follows plus the
        caller's own posts. Empty when the caller follows nobody.

        Args:
            limit: Maximum number of posts (default 50)
            before_id: Get posts before this ID (for pagination)
            after_id: Get posts after this ID (for refresh)

        Returns:
            Dict with posts, has_more, next_before_id
        """
        params: Dict[str, Any] = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        if after_id is not None:
            params["after_id"] = after_id
        return await self.client.request("GET", "/social/timeline/home", params=params)

    async def get_public_timeline(
        self,
        limit: int = 50,
        before_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Get public timeline (all public posts).

        Args:
            limit: Maximum number of posts (default 50)
            before_id: Get posts before this ID

        Returns:
            Dict with posts, has_more, next_before_id
        """
        params: Dict[str, Any] = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        return await self.client.request(
            "GET", "/social/timeline/public", params=params
        )

    async def get_federated_timeline(
        self,
        limit: int = 50,
        cursor: Optional[str] = None,
        include_replies: bool = False,
        origin: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Get the federated timeline: public posts received from peer servers.

        Args:
            limit: Maximum number of posts (default 50, at most 100)
            cursor: ``next_cursor`` from the previous page
            include_replies: Also list replies
            origin: Only posts from this peer domain

        Returns:
            Dict with posts (each with origin_domain, actor, content,
            content_html, url, ...), has_more, next_cursor
        """
        params: Dict[str, Any] = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        if include_replies:
            params["include_replies"] = "true"
        if origin:
            params["origin"] = origin
        return await self.client.request(
            "GET", "/social/timeline/federated", params=params
        )

    async def get_friends_timeline(
        self,
        limit: int = 50,
        before_id: Optional[int] = None,
        after_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Get friends timeline (public + private posts from mutual follows).

        A friend is a mutual follow: two accounts that each follow one another.

        Args:
            limit: Maximum number of posts (default 50)
            before_id: Get posts before this ID (for pagination)
            after_id: Get posts after this ID (for refresh)

        Returns:
            Dict with posts, has_more, next_before_id
        """
        params: Dict[str, Any] = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        if after_id is not None:
            params["after_id"] = after_id
        return await self.client.request(
            "GET", "/social/timeline/friends", params=params
        )

    async def get_user_timeline(
        self,
        user_id: int,
        include_replies: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get posts from a specific user's profile.

        Args:
            user_id: ID of the user
            include_replies: Include reply posts (default False)
            limit: Maximum number of posts
            offset: Number to skip

        Returns:
            Dict with posts, has_more
        """
        params: Dict[str, Any] = {
            "include_replies": include_replies,
            "limit": limit,
            "offset": offset,
        }
        return await self.client.request(
            "GET", f"/social/timeline/user/{user_id}", params=params
        )

    async def get_hashtag_timeline(
        self,
        tag_name: str,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get posts with a specific hashtag.

        Args:
            tag_name: Hashtag name (without #)
            limit: Maximum number of posts
            offset: Number to skip

        Returns:
            Dict with posts, has_more
        """
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        return await self.client.request(
            "GET", f"/social/timeline/tag/{tag_name}", params=params
        )

    async def list_tags(
        self,
        limit: int = 100,
        offset: int = 0,
        order_by: str = "count",
        order_desc: bool = True,
    ) -> Dict[str, Any]:
        """
        List all hashtags with their post counts.

        Args:
            limit: Maximum number of tags to return
            offset: Number of tags to skip
            order_by: Sort by "count", "name", or "created"
            order_desc: Sort descending if True

        Returns:
            Dict with tags list, total count, limit, offset
        """
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "order_by": order_by,
            "order_desc": order_desc,
        }
        return await self.client.request("GET", "/social/tags", params=params)

    # =========================================================================
    # Follow Operations
    # =========================================================================

    async def follow_user(
        self,
        user_id: int,
    ) -> Dict[str, Any]:
        """
        Follow a user.

        Args:
            user_id: ID of user to follow

        Returns:
            Confirmation message
        """
        payload = {"user_id": user_id}
        return await self.client.request("POST", "/social/follow", json=payload)

    async def unfollow_user(
        self,
        user_id: int,
    ) -> Dict[str, Any]:
        """
        Unfollow a user.

        Args:
            user_id: ID of user to unfollow

        Returns:
            Confirmation with unfollowed status
        """
        return await self.client.request("DELETE", f"/social/follow/{user_id}")

    async def check_following(
        self,
        user_id: int,
    ) -> Dict[str, Any]:
        """
        Check if current user is following another user.

        Args:
            user_id: ID of user to check

        Returns:
            Dict with is_following flag
        """
        return await self.client.request("GET", f"/social/follow/check/{user_id}")

    async def is_following(self, user_id: int) -> bool:
        """
        Check if current user is following another user.

        Args:
            user_id: ID of user to check

        Returns:
            True if following, False otherwise
        """
        result = await self.check_following(user_id)
        return result.get("is_following", False)

    async def get_followers(
        self,
        user_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get list of users following a user.

        Args:
            user_id: ID of the user
            limit: Maximum number of results
            offset: Number to skip

        Returns:
            Dict with followers list and total
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request(
            "GET", f"/social/followers/{user_id}", params=params
        )

    async def get_following(
        self,
        user_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get list of users a user is following.

        Args:
            user_id: ID of the user
            limit: Maximum number of results
            offset: Number to skip

        Returns:
            Dict with following list and total
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request(
            "GET", f"/social/following/{user_id}", params=params
        )

    async def get_friends(
        self,
        user_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get list of a user's friends (mutual follows).

        Args:
            user_id: ID of the user
            limit: Maximum number of results
            offset: Number to skip

        Returns:
            Dict with friends list and total
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request(
            "GET", f"/social/friends/{user_id}", params=params
        )

    async def get_follow_stats(
        self,
        user_id: int,
    ) -> Dict[str, Any]:
        """
        Get follower/following counts for a user.

        Args:
            user_id: ID of the user

        Returns:
            Dict with followers_count and following_count
        """
        return await self.client.request("GET", f"/social/follow/stats/{user_id}")

    # =========================================================================
    # User Blocking Operations
    # =========================================================================

    async def block_user(
        self,
        user_id: int,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Block a user. Their posts won't appear in your feeds.

        Args:
            user_id: ID of user to block
            reason: Optional private reason for blocking

        Returns:
            Dict with block info
        """
        params = {}
        if reason:
            params["reason"] = reason
        return await self.client.request(
            "POST", f"/social/block/{user_id}", params=params
        )

    async def unblock_user(
        self,
        user_id: int,
    ) -> Dict[str, Any]:
        """
        Unblock a previously blocked user.

        Args:
            user_id: ID of user to unblock

        Returns:
            Dict with unblock status
        """
        return await self.client.request("DELETE", f"/social/block/{user_id}")

    async def check_blocked(
        self,
        user_id: int,
    ) -> Dict[str, Any]:
        """
        Check if you have blocked a user.

        Args:
            user_id: ID of user to check

        Returns:
            Dict with is_blocked flag
        """
        return await self.client.request("GET", f"/social/block/check/{user_id}")

    async def is_blocked(self, user_id: int) -> bool:
        """
        Check if current user has blocked another user.

        Args:
            user_id: ID of user to check

        Returns:
            True if blocked, False otherwise
        """
        result = await self.check_blocked(user_id)
        return result.get("is_blocked", False)

    async def get_blocked_users(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get list of users you have blocked.

        Args:
            limit: Maximum number of results
            offset: Number to skip

        Returns:
            Dict with blocked_users list
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request("GET", "/social/blocks", params=params)

    # =========================================================================
    # Direct Message Operations
    # =========================================================================

    async def get_conversations(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        Get user's conversations sorted by last activity.

        Args:
            limit: Maximum number of conversations
            offset: Number to skip

        Returns:
            List of conversations
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request(
            "GET", "/social/dm/conversations", params=params
        )

    async def start_conversation(
        self,
        other_user_id: int,
    ) -> Dict[str, Any]:
        """
        Start or get existing 1:1 conversation with another user.

        Args:
            other_user_id: ID of the other user

        Returns:
            The conversation
        """
        params = {"other_user_id": other_user_id}
        return await self.client.request(
            "POST", "/social/dm/conversations", params=params
        )

    async def create_group_conversation(
        self,
        participant_ids: List[int],
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Create a new group conversation.

        Args:
            participant_ids: List of user IDs to include
            name: Optional name for the group

        Returns:
            The conversation
        """
        payload: Dict[str, Any] = {"participant_ids": participant_ids}
        if name is not None:
            payload["name"] = name
        return await self.client.request(
            "POST", "/social/dm/conversations/group", json=payload
        )

    async def get_messages(
        self,
        conversation_id: int,
        limit: int = 50,
        before_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Get messages in a conversation.

        Args:
            conversation_id: ID of the conversation
            limit: Maximum number of messages
            before_id: Get messages before this ID

        Returns:
            List of messages
        """
        params: Dict[str, Any] = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        return await self.client.request(
            "GET", f"/social/dm/conversations/{conversation_id}/messages", params=params
        )

    async def send_message(
        self,
        conversation_id: int,
        content: str,
        attachment_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Send a message in a conversation.

        Args:
            conversation_id: ID of the conversation
            content: Message content
            attachment_ids: Optional list of file attachment IDs

        Returns:
            The sent message
        """
        payload: Dict[str, Any] = {"content": content}
        if attachment_ids is not None:
            payload["attachment_ids"] = attachment_ids
        return await self.client.request(
            "POST", f"/social/dm/conversations/{conversation_id}/messages", json=payload
        )

    async def mark_conversation_read(
        self,
        conversation_id: int,
    ) -> Dict[str, Any]:
        """
        Mark a conversation as read.

        Args:
            conversation_id: ID of the conversation

        Returns:
            Confirmation message
        """
        return await self.client.request(
            "POST", f"/social/dm/conversations/{conversation_id}/read"
        )

    # =========================================================================
    # File Upload Operations
    # =========================================================================

    async def upload_file(
        self,
        file_path: str,
        description: Optional[str] = None,
        alt_text: Optional[str] = None,
        downsample: bool = False,
        is_private: bool = False,
        purpose: Optional[str] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Upload a file for use as an attachment or durable blob.

        Args:
            file_path: Path to the file to upload
            description: Optional description
            alt_text: Optional alt text for accessibility
            downsample: If True, static raster images are re-encoded/shrunk
                server-side (good for avatars). Animated images and videos
                are never altered.
            is_private: If True, store as durable owner-only blob storage — the
                blob is hidden from public media grids and may be an arbitrary
                MIME type (bypasses the web-media allow-list).
            purpose: Optional organizational category for the blob.
            tags: Optional list of free-form tags for discoverability.
            metadata: Optional open key/value metadata bag (JSON object).

        Returns:
            File info with id, url, content_url, tags, purpose, metadata, etc.
            Includes ``downsampled`` (bool) and, when downsampled,
            ``original_size`` (pre-downsample byte count).
        """
        import os
        import mimetypes

        filename = os.path.basename(file_path)
        mime_type, _ = mimetypes.guess_type(file_path)
        if mime_type is None:
            mime_type = "application/octet-stream"

        with open(file_path, "rb") as f:
            file_content = f.read()

        return await self.upload_blob(
            data=file_content,
            filename=filename,
            mime_type=mime_type,
            description=description,
            alt_text=alt_text,
            downsample=downsample,
            is_private=is_private,
            purpose=purpose,
            tags=tags,
            metadata=metadata,
        )

    async def upload_blob(
        self,
        data: bytes,
        filename: str = "blob",
        mime_type: str = "application/octet-stream",
        description: Optional[str] = None,
        alt_text: Optional[str] = None,
        downsample: bool = False,
        is_private: bool = False,
        purpose: Optional[str] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Upload raw bytes as a blob (in-memory; no file on disk required).

        Convenient for bots storing memory snapshots / embedding packs directly
        from memory. See :meth:`upload_file` for the metadata arguments. Prefer
        ``is_private=True`` for arbitrary (non-web-media) blob types.

        Returns:
            File info with id, url, content_url, tags, purpose, metadata, etc.
        """
        files = {"file": (filename, data, mime_type)}
        form: Dict[str, Any] = {}
        if description is not None:
            form["description"] = description
        if alt_text is not None:
            form["alt_text"] = alt_text
        if downsample:
            form["downsample"] = "true"
        if is_private:
            form["is_private"] = "true"
        if purpose is not None:
            form["purpose"] = purpose
        if tags is not None:
            form["tags"] = json.dumps(list(tags))
        if metadata is not None:
            form["metadata"] = json.dumps(metadata)

        headers = {}
        if self.client.token:
            headers["Authorization"] = f"Bearer {self.client.token}"

        response = await self.client.client.post(
            "/social/files",
            headers=headers,
            files=files,
            data=form if form else None,
        )
        response.raise_for_status()
        return response.json()

    async def upload_encrypted_file(
        self,
        ciphertext: bytes,
        encryption_algorithm: str = "xchacha20poly1305",
        encryption_nonce: Optional[str] = None,
        filename: str = "attachment.enc",
        description: Optional[str] = None,
        alt_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Upload a client-encrypted attachment (E2EE media in transit, E5).

        The bytes are an opaque client-produced ciphertext; the server stores
        and serves them byte-for-byte and never downsamples, previews,
        transcodes, or MIME-checks them. The secret file key is NOT sent here —
        it is delivered to recipients inside the E2EE message body. Only the
        non-secret ``encryption_algorithm`` / ``encryption_nonce`` metadata is
        recorded alongside the blob.

        Args:
            ciphertext: The opaque encrypted attachment bytes.
            encryption_algorithm: Non-secret AEAD tag (default
                ``xchacha20poly1305``).
            encryption_nonce: Non-secret base64 nonce used for the wrap.
            filename: Opaque filename to store the blob under.
            description: Optional description.
            alt_text: Optional alt text.

        Returns:
            File info including ``is_encrypted`` (True), ``encryption_algorithm``,
            ``encryption_nonce``, ``id``, and ``url``.
        """
        files = {"file": (filename, ciphertext, "application/octet-stream")}
        data: Dict[str, Any] = {
            "is_encrypted": "true",
            "encryption_algorithm": encryption_algorithm,
        }
        if encryption_nonce is not None:
            data["encryption_nonce"] = encryption_nonce
        if description is not None:
            data["description"] = description
        if alt_text is not None:
            data["alt_text"] = alt_text

        headers = {}
        if self.client.token:
            headers["Authorization"] = f"Bearer {self.client.token}"

        response = await self.client.client.post(
            "/social/files",
            headers=headers,
            files=files,
            data=data,
        )
        response.raise_for_status()
        return response.json()

    async def fetch_encrypted_file_bytes(self, url: str) -> bytes:
        """Fetch the raw (still-encrypted) bytes of an uploaded attachment.

        Works with both absolute URLs and server-relative paths (e.g. the
        ``url`` returned by :meth:`upload_encrypted_file`). The caller is
        responsible for decrypting the returned ciphertext with the file key
        recovered from the E2EE message body.

        A path, or a URL on the API server's own origin, is fetched with the
        session token. Any other URL, such as the presigned object-storage
        link a server on the S3 backend returns, is fetched without it: the
        presigned URL carries its own authorization, S3 refuses a request
        with two, and the session token must not go to another host.
        """
        target = httpx.URL(url)
        api = self.client.client.base_url
        if target.is_absolute_url and (
            target.scheme,
            target.host,
            target.port,
        ) != (api.scheme, api.host, api.port):
            async with httpx.AsyncClient(timeout=self.client.client.timeout) as storage:
                response = await storage.get(url)
        else:
            headers = {}
            if self.client.token:
                headers["Authorization"] = f"Bearer {self.client.token}"
            response = await self.client.client.get(url, headers=headers)
        response.raise_for_status()
        return response.content

    async def get_file_info(
        self,
        file_id: int,
    ) -> Dict[str, Any]:
        """
        Get information about an uploaded file.

        Args:
            file_id: ID of the file

        Returns:
            File info with id, url, content_url, and (for the owner)
            purpose/tags/metadata/created_at/updated_at.
        """
        return await self.client.request("GET", f"/social/files/{file_id}")

    async def get_file_bytes(
        self,
        file_id: int,
        download: bool = False,
    ) -> bytes:
        """
        Fetch a blob's raw bytes by id (stable, backend-independent URL).

        Access mirrors read access to the file. For encrypted blobs this
        returns the opaque ciphertext.

        Args:
            file_id: ID of the blob.
            download: If True, request an attachment Content-Disposition.

        Returns:
            The raw file bytes.
        """
        headers = {}
        if self.client.token:
            headers["Authorization"] = f"Bearer {self.client.token}"
        params = {"download": "true"} if download else None
        response = await self.client.client.get(
            f"/social/files/{file_id}/content", headers=headers, params=params
        )
        response.raise_for_status()
        return response.content

    async def update_file_content(
        self,
        file_id: int,
        data: bytes,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Replace a blob's bytes in place, keeping its id (and content_url) stable.

        The blob keeps its id and id-addressed ``content_url``; writable
        backends also keep the same storage key so the public ``url`` is stable
        too. Owner-only. Encrypted media objects cannot be updated this way.

        Args:
            file_id: ID of the blob to overwrite.
            data: New bytes.
            filename: Optional filename for the multipart part.
            mime_type: Optional MIME override for the new bytes.

        Returns:
            Updated file info (same id, refreshed size/checksum/updated_at).
        """
        part_mime = mime_type or "application/octet-stream"
        files = {"file": (filename or "blob", data, part_mime)}
        form: Dict[str, Any] = {}
        if mime_type is not None:
            form["mime_type"] = mime_type

        headers = {}
        if self.client.token:
            headers["Authorization"] = f"Bearer {self.client.token}"

        response = await self.client.client.put(
            f"/social/files/{file_id}/content",
            headers=headers,
            files=files,
            data=form if form else None,
        )
        response.raise_for_status()
        return response.json()

    async def update_file_metadata(
        self,
        file_id: int,
        purpose: Any = _UNSET,
        tags: Any = _UNSET,
        metadata: Any = _UNSET,
        description: Any = _UNSET,
        alt_text: Any = _UNSET,
    ) -> Dict[str, Any]:
        """
        Update a blob's organizable metadata (owner-only).

        Only supplied arguments are changed; omit an argument to leave it
        unchanged. To clear a field, pass it explicitly: ``tags=[]`` clears all
        tags, ``metadata={}`` clears the bag, and ``purpose=""`` (or ``""`` for
        description/alt_text) clears it. ``tags`` and ``metadata`` are full
        replacements, not merges.

        Args:
            file_id: ID of the blob.
            purpose: New organizational category (or "" to clear).
            tags: Full replacement list of tags (or [] to clear).
            metadata: Full replacement key/value bag (or {} to clear).
            description: New description (or "" to clear).
            alt_text: New alt text (or "" to clear).

        Returns:
            Updated file info.
        """
        body: Dict[str, Any] = {}
        if purpose is not _UNSET:
            body["purpose"] = purpose
        if tags is not _UNSET:
            body["tags"] = list(tags) if tags is not None else None
        if metadata is not _UNSET:
            body["metadata"] = metadata
        if description is not _UNSET:
            body["description"] = description
        if alt_text is not _UNSET:
            body["alt_text"] = alt_text

        return await self.client.request(
            "PATCH", f"/social/files/{file_id}/metadata", json=body
        )

    async def list_user_files(
        self,
        user_id: Optional[int] = None,
        mime_type_prefix: Optional[str] = None,
        purpose: Optional[str] = None,
        tags: Optional[List[str]] = None,
        tag_match: str = "all",
        limit: int = 50,
        offset: int = 0,
        include_global: Optional[bool] = None,
        include_group_shared: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        List files uploaded by a user.

        Args:
            user_id: User ID to list files for (None for current user)
            mime_type_prefix: Filter by MIME type prefix (e.g., "image/", "video/")
            purpose: Filter by the exact organizational purpose category
            tags: Filter to files carrying these tags
            tag_match: "all" (default, AND) or "any" (OR) when multiple tags
            limit: Maximum number of files to return
            offset: Offset for pagination
            include_global: Whether to include files other users published
                globally. The endpoint defaults this to True, so the result is
                NOT just this user's own uploads unless you pass False. Left as
                None here to keep the server's default.
            include_group_shared: Likewise for files shared with the caller's
                groups.

        Returns:
            Dict with 'files' list and pagination info. Each file includes:
            - id, original_name, url, content_url, mime_type, file_size
            - description, alt_text, created_at, updated_at, post_id
            - purpose, tags, metadata (for the caller's own files)
        """
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "tag_match": tag_match,
        }
        if user_id is not None:
            params["user_id"] = user_id
        if mime_type_prefix is not None:
            params["mime_type_prefix"] = mime_type_prefix
        if include_global is not None:
            params["include_global"] = include_global
        if include_group_shared is not None:
            params["include_group_shared"] = include_group_shared
        if purpose is not None:
            params["purpose"] = purpose
        if tags:
            params["tags"] = ",".join(tags)

        return await self.client.request("GET", "/social/files", params=params)

    async def search_files(
        self,
        tags: Optional[List[str]] = None,
        tag_match: str = "all",
        purpose: Optional[str] = None,
        mime_type_prefix: Optional[str] = None,
        search: Optional[str] = None,
        user_id: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Search the caller's own durable blobs by tags/purpose/type/name.

        Strictly per-account: only the owner's blobs are returned (admin
        ``SocialFileRead`` is required to search another user via ``user_id``).

        Args:
            tags: Tags to filter by.
            tag_match: "all" (default, AND) or "any" (OR) when multiple tags.
            purpose: Filter by the exact organizational purpose category.
            mime_type_prefix: Filter by MIME type prefix.
            search: Case-insensitive filename filter.
            user_id: Owner to search (defaults to caller; admin-only otherwise).
            limit: Max results (1-200).
            offset: Pagination offset.

        Returns:
            Dict with 'files' (each including tags/purpose/metadata),
            'total_count', 'limit', 'offset'.
        """
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "tag_match": tag_match,
        }
        if tags:
            params["tags"] = ",".join(tags)
        if purpose is not None:
            params["purpose"] = purpose
        if mime_type_prefix is not None:
            params["mime_type_prefix"] = mime_type_prefix
        if search is not None:
            params["search"] = search
        if user_id is not None:
            params["user_id"] = user_id

        return await self.client.request("GET", "/social/files/search", params=params)

    async def list_media(
        self,
        search: Optional[str] = None,
        order_by: str = "newest",
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        List public media (images and videos) attached to public posts.

        Args:
            search: Case-insensitive term matched against the file name,
                description and alt text.
            order_by: One of "newest" (default), "oldest", "name", "popular".
            limit: Maximum number of items to return (1-100).
            offset: Offset for pagination.

        Returns:
            Dict with 'media' list and pagination info. Each item includes:
            - id, original_name, mime_type, file_size, url, created_at
            - description, alt_text, view_count, post_id, owner_id,
              owner_username
        """
        params: Dict[str, Any] = {
            "order_by": order_by,
            "limit": limit,
            "offset": offset,
        }
        if search is not None:
            params["search"] = search

        return await self.client.request("GET", "/social/media", params=params)

    async def delete_file(
        self,
        file_id: int,
    ) -> Dict[str, Any]:
        """
        Delete an uploaded file.

        Args:
            file_id: ID of the file to delete

        Returns:
            Status response

        Note:
            Only the file owner or an admin can delete a file.
            Files attached to posts may also be removed from those posts.
        """
        return await self.client.request("DELETE", f"/social/files/{file_id}")

    # =========================================================================
    # Link Shortening Operations
    # =========================================================================

    async def get_links(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get all shortened links created by the current user.

        Args:
            limit: Maximum number of links to return
            offset: Offset for pagination

        Returns:
            Dict with 'links' list and 'total' count
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request("GET", "/social/links", params=params)

    async def get_link(
        self,
        link_id: int,
    ) -> Dict[str, Any]:
        """
        Get a shortened link by ID with click statistics.

        Args:
            link_id: ID of the shortened link

        Returns:
            Link details including click count and recent clicks
        """
        return await self.client.request("GET", f"/social/links/{link_id}")

    async def create_link(
        self,
        url: str,
    ) -> Dict[str, Any]:
        """
        Create a shortened link.

        Args:
            url: The original URL to shorten

        Returns:
            The created shortened link with short_code and metadata
        """
        return await self.client.request("POST", "/social/links", json={"url": url})

    async def preview_link(
        self,
        url: str,
    ) -> Dict[str, Any]:
        """
        Preview link metadata without creating a shortened link.

        Args:
            url: The URL to fetch metadata for

        Returns:
            OpenGraph/Twitter Card metadata for the URL
        """
        params = {"url": url}
        return await self.client.request("GET", "/social/links/preview", params=params)

    # =========================================================================
    # Custom Emoji Operations
    # =========================================================================

    async def list_emojis(
        self,
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List enabled custom emojis available for use.

        Args:
            limit: Maximum number of emojis to return
            offset: Offset for pagination
            search: Optional name substring filter

        Returns:
            Dict with 'emojis' list and 'total' count
        """
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if search is not None:
            params["search"] = search
        return await self.client.request("GET", "/social/emojis", params=params)

    async def get_my_emojis(
        self,
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List custom emojis owned by the current user.

        Args:
            limit: Maximum number of emojis to return
            offset: Offset for pagination
            search: Optional name substring filter

        Returns:
            Dict with 'emojis' list and 'total' count
        """
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if search is not None:
            params["search"] = search
        return await self.client.request("GET", "/social/emojis/mine", params=params)

    async def create_emoji(
        self,
        name: str,
        image_url: Optional[str] = None,
        unicode: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Create a custom emoji owned by the current user.

        Args:
            name: The shortcode name (used as ``:name:``)
            image_url: URL of the emoji image (http/https)
            unicode: A unicode character to use instead of an image
            description: Optional description

        Returns:
            The created emoji
        """
        payload: Dict[str, Any] = {"name": name}
        if image_url is not None:
            payload["image_url"] = image_url
        if unicode is not None:
            payload["unicode"] = unicode
        if description is not None:
            payload["description"] = description
        return await self.client.request("POST", "/social/emojis", json=payload)

    async def update_emoji(
        self,
        emoji_id: int,
        image_url: Optional[str] = None,
        unicode: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Update a custom emoji's image, unicode or description.

        Args:
            emoji_id: ID of the emoji to update
            image_url: New image URL
            unicode: New unicode character
            description: New description

        Returns:
            The updated emoji
        """
        payload: Dict[str, Any] = {}
        if image_url is not None:
            payload["image_url"] = image_url
        if unicode is not None:
            payload["unicode"] = unicode
        if description is not None:
            payload["description"] = description
        return await self.client.request(
            "PUT", f"/social/emojis/{emoji_id}", json=payload
        )

    async def delete_emoji(
        self,
        emoji_id: int,
    ) -> Dict[str, Any]:
        """
        Delete a custom emoji. Only the owner can delete.

        Args:
            emoji_id: ID of the emoji to delete
        """
        return await self.client.request("DELETE", f"/social/emojis/{emoji_id}")

    async def transfer_emoji(
        self,
        emoji_id: int,
        new_owner_user_id: Optional[int] = None,
        new_owner_group_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Transfer ownership of a custom emoji to another user or group.

        Args:
            emoji_id: ID of the emoji to transfer
            new_owner_user_id: New owner user ID
            new_owner_group_id: New owner group ID

        Returns:
            The updated emoji
        """
        params: Dict[str, Any] = {}
        if new_owner_user_id is not None:
            params["new_owner_user_id"] = new_owner_user_id
        if new_owner_group_id is not None:
            params["new_owner_group_id"] = new_owner_group_id
        return await self.client.request(
            "POST", f"/social/emojis/{emoji_id}/transfer", params=params
        )

    async def import_slack_emojis(
        self,
        emoji_map: Dict[str, str],
    ) -> Dict[str, Any]:
        """
        Import custom emojis from a Slack ``emoji.json`` export.

        Args:
            emoji_map: Slack ``{name: value}`` mapping where value is an
                image URL or an ``alias:other`` reference. A raw Slack export
                wrapped in ``{"emoji": {...}}`` is also accepted.

        Returns:
            ``{"created": [...], "skipped": [...], "errors": [...]}``
        """
        return await self.client.request(
            "POST", "/social/emojis/import/slack", json=emoji_map
        )


class MemoryAPI:
    """API client for per-account bot memory (durable, queryable, scoped).

    Every call operates on the authenticated account's OWN memory. ``audience``
    (``public`` | ``user:<id>`` | ``group:<convo>``) scopes visibility; recall
    filters by the audiences allowed in the caller's current reply context, so
    a fact learned in a DM is never returned in a public context.

    Usage::

        await client.memory.remember(
            subject_type="user", subject_id="42", slot="fact:ab12",
            kind="fact", content="prefers rust", audience="public")
        hits = await client.memory.recall(
            subject_type="user", subject_id="42", audiences=["public"])
        await client.memory.forget(subject_type="user", subject_id="42")
    """

    def __init__(self, client: "TxwtfClient"):
        self.client: "TxwtfClient" = client

    async def remember(
        self,
        *,
        subject_type: str,
        subject_id: Any,
        slot: str,
        kind: str,
        content: str,
        audience: str,
        salience: float = 0.5,
        source_ref: Optional[str] = None,
        ttl: Optional[int] = None,
        embedding: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        """Store/upsert one memory. Returns the stored row's identifying fields."""
        payload: Dict[str, Any] = {
            "subject_type": subject_type,
            "subject_id": str(subject_id),
            "slot": slot,
            "kind": kind,
            "content": content,
            "audience": audience,
            "salience": salience,
            "source_ref": source_ref,
            "ttl": ttl,
            "embedding": embedding,
        }
        return await self.client.request("POST", "/memory/remember", json=payload)

    async def recall(
        self,
        *,
        subject_type: str,
        subject_id: Any,
        audiences: List[str],
        kinds: Optional[List[str]] = None,
        limit: int = 6,
        query_embedding: Optional[List[float]] = None,
    ) -> List[Dict[str, Any]]:
        """Recall this account's memories about a subject (audience-filtered)."""
        payload: Dict[str, Any] = {
            "subject_type": subject_type,
            "subject_id": str(subject_id),
            "audiences": list(audiences),
            "kinds": list(kinds) if kinds else None,
            "limit": limit,
            "query_embedding": query_embedding,
        }
        result = await self.client.request("POST", "/memory/recall", json=payload)
        return result.get("memories", []) if result else []

    async def forget(self, *, subject_type: str, subject_id: Any) -> int:
        """Delete this account's memories about a subject. Returns the count."""
        payload = {"subject_type": subject_type, "subject_id": str(subject_id)}
        result = await self.client.request("POST", "/memory/forget", json=payload)
        return result.get("deleted", 0) if result else 0


class RegistryAPI:
    """
    API client for hierarchical registry operations.

    The registry provides a Windows Registry / DNS-like hierarchical
    key-value store. Keys are addressed using a path-like syntax.

    Usage:
        # Set a value
        await client.registry.set("app", "config", "theme", value="dark")

        # Get a value
        result = await client.registry.get("app", "config", "theme")

        # Get a subtree
        config = await client.registry.get("app", "config")

        # Delete a key
        await client.registry.delete("app", "config", "theme")

        # List children
        children = await client.registry.children("app", "config")

        # Increment a counter
        new_val = await client.registry.increment("stats", "visits", amount=1)
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    def _keys_to_path(self, *keys: Any) -> str:
        """Convert key arguments to URL path."""
        if not keys:
            return "/"
        return "/" + "/".join(str(k) for k in keys)

    async def get(
        self,
        *keys: Any,
        default: Any = None,
    ) -> Any:
        """
        Get a value from the registry.

        Args:
            *keys: Path components (e.g., "app", "config", "theme")
            default: Default value if key doesn't exist

        Returns:
            The value at the path, or the subtree if path is a container
        """
        path = self._keys_to_path(*keys)
        try:
            result = await self.client.request("GET", f"/registry{path}")
            if not result.get("exists", True):
                return default
            return result.get("value", default)
        except Exception:
            return default

    async def set(
        self,
        *keys: Any,
        value: Any,
        expire: int = 0,
    ) -> Dict[str, Any]:
        """
        Set a value in the registry.

        Args:
            *keys: Path components (e.g., "app", "config", "theme")
            value: The value to set (can be dict/list for nested values)
            expire: TTL in seconds (0 = no expiry)

        Returns:
            Response with path, value, and exists status
        """
        path = self._keys_to_path(*keys)
        payload = {
            "value": value,
            "expire": expire,
        }
        return await self.client.request("PUT", f"/registry{path}", json=payload)

    async def delete(
        self,
        *keys: Any,
    ) -> Dict[str, Any]:
        """
        Delete a key and its subtree from the registry.

        Args:
            *keys: Path components

        Returns:
            Response with path and deleted status
        """
        path = self._keys_to_path(*keys)
        return await self.client.request("DELETE", f"/registry{path}")

    async def has(
        self,
        *keys: Any,
    ) -> bool:
        """
        Check if a key exists in the registry.

        Args:
            *keys: Path components

        Returns:
            True if the key exists
        """
        path = self._keys_to_path(*keys)
        try:
            result = await self.client.request("GET", f"/registry{path}")
            return result.get("exists", False)
        except Exception:
            return False

    async def children(
        self,
        *keys: Any,
    ) -> List[str]:
        """
        List children at a registry path.

        Args:
            *keys: Path components

        Returns:
            List of child key names
        """
        path = self._keys_to_path(*keys)
        if path == "/":
            result = await self.client.request("GET", "/registry/_children")
        else:
            result = await self.client.request("GET", f"/registry{path}/_children")
        return result.get("children", [])

    async def find(
        self,
        *keys: Any,
        pattern: str = ".*",
        depth: Optional[int] = None,
    ) -> List[List[str]]:
        """
        Find keys matching a pattern.

        Args:
            *keys: Path to start search from
            pattern: Regex pattern to match
            depth: Maximum depth to search. By default the server's own cap
                applies (16 in txwtf 0.4); the server rejects a larger value
                with 422.

        Returns:
            List of matching key paths
        """
        path = self._keys_to_path(*keys)
        payload: Dict[str, Any] = {"pattern": pattern}
        if depth is not None:
            payload["depth"] = depth
        if path == "/":
            result = await self.client.request("POST", "/registry/_find", json=payload)
        else:
            result = await self.client.request(
                "POST", f"/registry{path}/_find", json=payload
            )
        return result.get("matches", [])

    async def increment(
        self,
        *keys: Any,
        amount: Union[int, float] = 1,
    ) -> Any:
        """
        Increment a numeric value in the registry.

        Args:
            *keys: Path to the value
            amount: Amount to increment by (default 1)

        Returns:
            The new value after incrementing
        """
        path = self._keys_to_path(*keys)
        payload = {
            "amount": amount,
        }
        result = await self.client.request(
            "POST", f"/registry{path}/_inc", json=payload
        )
        return result.get("new_value")

    # Convenience aliases to match txwtf.core.registry interface
    async def get_registry(self, *keys: Any, default: Any = None) -> Any:
        """Alias for get() to match core.registry interface."""
        return await self.get(*keys, default=default)

    async def set_registry(self, *keys: Any, value: Any, expire: int = 0) -> None:
        """Alias for set() to match core.registry interface."""
        await self.set(*keys, value=value, expire=expire)

    async def has_registry(self, *keys: Any) -> bool:
        """Alias for has() to match core.registry interface."""
        return await self.has(*keys)

    async def remove_registry(self, *keys: Any) -> None:
        """Alias for delete() to match core.registry interface."""
        await self.delete(*keys)

    async def list_registry(self, *keys: Any) -> List[str]:
        """Alias for children() to match core.registry interface."""
        return await self.children(*keys)

    async def find_registry(
        self,
        *keys: Any,
        pattern: str = ".*",
        depth: Optional[int] = None,
    ) -> List[List[str]]:
        """Alias for find() to match core.registry interface."""
        return await self.find(*keys, pattern=pattern, depth=depth)

    async def inc_registry(self, *keys: Any, amount: Union[int, float] = 1) -> Any:
        """Alias for increment() to match core.registry interface."""
        return await self.increment(*keys, amount=amount)


class WebSocketClient:
    """
    WebSocket client for real-time event streaming.

    Provides two modes of operation:
    - stream(): Returns an async iterator for consuming events
    - subscribe(): Registers callbacks for specific event types/channels

    Usage:
        # Async iterator mode
        async for event in client.ws.stream(['events.user', 'events.market']):
            print(event)

        # Callback mode
        await client.ws.connect(['events.user'])
        client.ws.on_event('user.login', my_callback)
        # ... later
        await client.ws.disconnect()
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client
        self._websocket: Any = None  # WebSocketClientProtocol when connected
        self._connected: bool = False
        self._channels: List[str] = []
        self._event_callbacks: Dict[str, Set[Callable]] = {}
        self._channel_callbacks: Dict[str, Set[Callable]] = {}
        self._running: bool = False
        self._listen_task: Optional[asyncio.Task] = None

    def _get_ws_url(self) -> str:
        """Convert HTTP base URL to WebSocket URL."""
        base = self.client.base_url
        if base.startswith("https://"):
            return base.replace("https://", "wss://")
        return base.replace("http://", "ws://")

    async def _get_ticket(self) -> Optional[str]:
        """Get a single-use ticket for one handshake from ``POST /ws/ticket``.

        A ticket is used once and expires in 30 seconds, so every connect
        gets a new one. Returns None if the server predates tickets (404).

        Raises:
            httpx.HTTPStatusError: If the server refuses (e.g. 401 for an
                invalid or expired session).
        """
        response = await self.client.client.post(
            "/ws/ticket",
            json={},
            headers={"Authorization": f"Bearer {self.client.token}"},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["ticket"]

    async def connect(
        self,
        channels: Optional[List[str]] = None,
        subscribe_user_status_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Connect to the WebSocket server.

        Args:
            channels: List of channels to subscribe to (e.g., ['events.user', 'events.market'])
            subscribe_user_status_ids: Optional list of user IDs to subscribe to status updates for

        Returns:
            Connection confirmation message

        Raises:
            RuntimeError: If websockets library is not installed
            Exception: If connection fails
        """
        if not HAS_WEBSOCKETS:
            raise RuntimeError(
                "websockets library is required for WebSocket support. "
                "Install it with: pip install 'txwtf-client[ws]'"
            )

        if self._connected:
            await self.disconnect()

        self._channels = channels or ["events.public"]

        # Add status channels if specified
        if subscribe_user_status_ids:
            for user_id in subscribe_user_status_ids:
                status_channel = self.get_user_status_channel(user_id)
                if status_channel not in self._channels:
                    self._channels.append(status_channel)

        ws_url = self._get_ws_url()
        channel_str = ",".join(self._channels)
        url = f"{ws_url}/ws/events?channels={channel_str}"

        if self.client.token:
            # The JWT stays out of the URL (and so out of proxy logs) unless
            # the server is too old to issue tickets.
            ticket = await self._get_ticket()
            if ticket is not None:
                url += f"&ticket={quote(ticket, safe='')}"
            else:
                logger.debug(
                    "Server has no POST /ws/ticket; authenticating the "
                    "WebSocket with ?token="
                )
                url += f"&token={quote(self.client.token, safe='')}"

        self._websocket = await websockets.connect(url)

        # Wait for connection confirmation
        response = await self._websocket.recv()
        data = json.loads(response)

        if data.get("type") == "connected":
            self._connected = True
            return data
        else:
            await self._websocket.close()
            raise Exception(f"Connection failed: {data}")

    async def disconnect(self) -> None:
        """Disconnect from the WebSocket server."""
        self._running = False

        if self._listen_task:
            self._listen_task.cancel()
            try:
                await self._listen_task
            except asyncio.CancelledError:
                pass
            self._listen_task = None

        if self._websocket:
            await self._websocket.close()
            self._websocket = None

        self._connected = False
        self._event_callbacks.clear()
        self._channel_callbacks.clear()

    async def stream(
        self,
        channels: Optional[List[str]] = None,
        subscribe_user_status_ids: Optional[List[int]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Stream events as an async iterator.

        Args:
            channels: List of channels to subscribe to
            subscribe_user_status_ids: Optional list of user IDs to subscribe to status updates for

        Yields:
            Event dictionaries

        Example:
            async for event in client.ws.stream(['events.user']):
                print(f"Event: {event['event_type']}")

            # Subscribe to specific user status updates
            async for event in client.ws.stream(subscribe_user_status_ids=[123, 456]):
                if event['event_type'] == 'user_status_changed':
                    print(f"User {event['data']['username']} is now {event['data']['new_status']}")
        """
        if not self._connected:
            await self.connect(channels, subscribe_user_status_ids)

        try:
            while self._websocket:
                try:
                    message = await self._websocket.recv()
                    data = json.loads(message)

                    # Skip system messages
                    if data.get("type") in ("connected", "pong"):
                        continue

                    yield data
                except websockets.exceptions.ConnectionClosed:
                    break
        finally:
            await self.disconnect()

    async def ping(self) -> bool:
        """
        Send a ping to the server.

        Returns:
            True if ping was sent, False if not connected
        """
        if not self._connected or not self._websocket:
            return False

        try:
            await self._websocket.send(json.dumps({"type": "ping"}))
            return True
        except Exception:
            return False

    def on_event(
        self, event_type: str, callback: Callable[[Dict[str, Any]], None]
    ) -> None:
        """
        Register a callback for a specific event type.

        Args:
            event_type: Event type to listen for (e.g., 'user.login', 'market.price_update')
                        Use '*' to listen to all events
            callback: Function to call with the event data
        """
        if event_type not in self._event_callbacks:
            self._event_callbacks[event_type] = set()
        self._event_callbacks[event_type].add(callback)

    def off_event(
        self, event_type: str, callback: Callable[[Dict[str, Any]], None]
    ) -> None:
        """
        Remove a callback for a specific event type.

        Args:
            event_type: Event type
            callback: Function to remove
        """
        if event_type in self._event_callbacks:
            self._event_callbacks[event_type].discard(callback)

    def on_channel(
        self, channel: str, callback: Callable[[Dict[str, Any]], None]
    ) -> None:
        """
        Register a callback for a specific channel.

        Args:
            channel: Channel to listen on (e.g., 'events.user.123')
            callback: Function to call with the event data
        """
        if channel not in self._channel_callbacks:
            self._channel_callbacks[channel] = set()
        self._channel_callbacks[channel].add(callback)

    def off_channel(
        self, channel: str, callback: Callable[[Dict[str, Any]], None]
    ) -> None:
        """
        Remove a callback for a specific channel.

        Args:
            channel: Channel
            callback: Function to remove
        """
        if channel in self._channel_callbacks:
            self._channel_callbacks[channel].discard(callback)

    async def start_listening(self) -> None:
        """
        Start background task to dispatch events to callbacks.

        Call this after connect() and after registering callbacks.
        Events will be dispatched to registered on_event/on_channel callbacks.
        """
        if not self._connected:
            raise RuntimeError("Not connected. Call connect() first.")

        if self._running:
            return

        self._running = True
        self._listen_task = asyncio.create_task(self._listen_loop())

    async def _listen_loop(self) -> None:
        """Background task that listens for messages and dispatches to callbacks."""
        try:
            while self._running and self._websocket:
                try:
                    message = await self._websocket.recv()
                    data = json.loads(message)

                    # Skip system messages
                    if data.get("type") in ("connected", "pong"):
                        continue

                    # Dispatch to callbacks
                    self._dispatch(data)

                except websockets.exceptions.ConnectionClosed:
                    break
                except Exception:
                    continue
        finally:
            self._running = False

    def _dispatch(self, event: Dict[str, Any]) -> None:
        """Dispatch an event to registered callbacks."""
        event_type = event.get("event_type", "")
        category = event.get("category", "")
        channel = event.get("channel", "")

        # Dispatch to event type callbacks
        if event_type in self._event_callbacks:
            for callback in self._event_callbacks[event_type]:
                try:
                    callback(event)
                except Exception:
                    pass

        # Dispatch to category callbacks
        if category in self._event_callbacks:
            for callback in self._event_callbacks[category]:
                try:
                    callback(event)
                except Exception:
                    pass

        # Dispatch to channel callbacks
        if channel in self._channel_callbacks:
            for callback in self._channel_callbacks[channel]:
                try:
                    callback(event)
                except Exception:
                    pass

        # Dispatch to wildcard callbacks
        if "*" in self._event_callbacks:
            for callback in self._event_callbacks["*"]:
                try:
                    callback(event)
                except Exception:
                    pass

    @property
    def connected(self) -> bool:
        """Return whether the WebSocket is connected."""
        return self._connected

    # =========================================================================
    # Status Subscription Helpers
    # =========================================================================

    def get_user_status_channel(self, user_id: int) -> str:
        """
        Get the channel name for a user's status updates.

        Args:
            user_id: User ID to get status channel for

        Returns:
            Channel name for the user's status updates
        """
        return f"events.user.{user_id}.status"

    async def subscribe_user_status(
        self,
        user_ids: List[int],
        callback: Callable[[Dict[str, Any]], None],
    ) -> None:
        """
        Subscribe to status updates for specific users.

        This is a convenience method that:
        1. Adds the user status channels to the subscription
        2. Registers the callback for status change events

        Note: The WebSocket must be reconnected with the new channels.
        Call reconnect_with_status_channels() after calling this.

        Args:
            user_ids: List of user IDs to subscribe to
            callback: Function to call when status changes

        Example:
            def on_status_change(event):
                user_id = event['data']['user_id']
                new_status = event['data']['new_status']
                print(f"User {user_id} is now {new_status}")

            await client.ws.subscribe_user_status([123, 456], on_status_change)
            await client.ws.reconnect_with_status_channels()
        """
        for user_id in user_ids:
            channel = self.get_user_status_channel(user_id)
            if channel not in self._channels:
                self._channels.append(channel)
            self.on_channel(channel, callback)

        # Also register for the event type
        self.on_event("user_status_changed", callback)

    async def unsubscribe_user_status(
        self,
        user_ids: List[int],
        callback: Callable[[Dict[str, Any]], None],
    ) -> None:
        """
        Unsubscribe from status updates for specific users.

        Args:
            user_ids: List of user IDs to unsubscribe from
            callback: The callback function to remove
        """
        for user_id in user_ids:
            channel = self.get_user_status_channel(user_id)
            self.off_channel(channel, callback)
            if channel in self._channels:
                self._channels.remove(channel)

        # Check if we should remove the event type callback
        # Only remove if no other user status channels are subscribed
        has_status_channels = any(
            ch.startswith("events.user.") and ch.endswith(".status")
            for ch in self._channels
        )
        if not has_status_channels:
            self.off_event("user_status_changed", callback)

    async def reconnect_with_status_channels(self) -> Dict[str, Any]:
        """
        Reconnect with the current channel list (including status channels).

        Call this after subscribe_user_status() to apply the subscription.

        Returns:
            Connection confirmation message
        """
        was_running = self._running
        callbacks_event = dict(self._event_callbacks)
        callbacks_channel = dict(self._channel_callbacks)

        if self._connected:
            await self.disconnect()

        # Restore callbacks before connect
        self._event_callbacks = callbacks_event
        self._channel_callbacks = callbacks_channel

        result = await self.connect(self._channels)

        if was_running:
            await self.start_listening()

        return result


class StreamAPI:
    """
    API for managing user-created message streams.

    Streams are user-owned channels for publishing and subscribing to messages.
    They support various visibility levels (private, group, public, anonymous)
    and permission-based access control.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # =========================================================================
    # Stream CRUD
    # =========================================================================

    async def create(
        self,
        name: str,
        slug: str,
        description: Optional[str] = None,
        visibility: str = "private",
        owner_group_id: Optional[int] = None,
        max_subscribers: Optional[int] = None,
        message_retention_hours: Optional[int] = None,
        allow_anonymous_read: bool = False,
    ) -> Dict[str, Any]:
        """
        Create a new stream.

        Args:
            name: Display name for the stream
            slug: URL-friendly identifier (unique)
            description: Optional description
            visibility: One of 'private', 'group', 'public', 'anonymous'
            owner_group_id: Group that co-owns the stream (for group visibility)
            max_subscribers: Maximum number of subscribers allowed
            message_retention_hours: Hours to retain messages
            allow_anonymous_read: Whether unauthenticated users can read

        Returns:
            Created stream details
        """
        payload = {
            "name": name,
            "slug": slug,
            "visibility": visibility,
            "allow_anonymous_read": allow_anonymous_read,
        }
        if description is not None:
            payload["description"] = description
        if owner_group_id is not None:
            payload["owner_group_id"] = owner_group_id
        if max_subscribers is not None:
            payload["max_subscribers"] = max_subscribers
        if message_retention_hours is not None:
            payload["message_retention_hours"] = message_retention_hours

        return await self.client.request("POST", "/streams/", json=payload)

    async def get(self, stream_id: int) -> Dict[str, Any]:
        """
        Get stream details.

        Args:
            stream_id: ID of the stream

        Returns:
            Stream details
        """
        return await self.client.request("GET", f"/streams/{stream_id}")

    async def update(
        self,
        stream_id: int,
        name: Optional[str] = None,
        description: Optional[str] = None,
        visibility: Optional[str] = None,
        max_subscribers: Optional[int] = None,
        message_retention_hours: Optional[int] = None,
        allow_anonymous_read: Optional[bool] = None,
        enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Update stream settings.

        Args:
            stream_id: ID of the stream
            name: New display name
            description: New description
            visibility: New visibility setting
            max_subscribers: New max subscribers limit
            message_retention_hours: New retention period
            allow_anonymous_read: New anonymous read setting
            enabled: Enable/disable the stream

        Returns:
            Updated stream details
        """
        payload = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if visibility is not None:
            payload["visibility"] = visibility
        if max_subscribers is not None:
            payload["max_subscribers"] = max_subscribers
        if message_retention_hours is not None:
            payload["message_retention_hours"] = message_retention_hours
        if allow_anonymous_read is not None:
            payload["allow_anonymous_read"] = allow_anonymous_read
        if enabled is not None:
            payload["enabled"] = enabled

        return await self.client.request("PUT", f"/streams/{stream_id}", json=payload)

    async def delete(self, stream_id: int) -> Dict[str, Any]:
        """
        Delete a stream.

        Args:
            stream_id: ID of the stream

        Returns:
            Confirmation message
        """
        return await self.client.request("DELETE", f"/streams/{stream_id}")

    # =========================================================================
    # Stream Discovery
    # =========================================================================

    async def list(
        self,
        visibility: Optional[str] = None,
        owned_only: bool = False,
        subscribed_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        List streams accessible to the current user.

        Args:
            visibility: Filter by visibility type
            owned_only: Only show streams owned by user
            subscribed_only: Only show subscribed streams

        Returns:
            List of stream details
        """
        params = {}
        if visibility is not None:
            params["visibility"] = visibility
        if owned_only:
            params["owned_only"] = True
        if subscribed_only:
            params["subscribed_only"] = True

        return await self.client.request("GET", "/streams/", params=params)

    async def search(
        self,
        query: Optional[str] = None,
        visibility: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Search for public streams.

        Args:
            query: Search query (matches name, slug, description)
            visibility: Filter by visibility

        Returns:
            List of matching streams
        """
        params = {}
        if query is not None:
            params["query"] = query
        if visibility is not None:
            params["visibility"] = visibility

        return await self.client.request("GET", "/streams/search", params=params)

    # =========================================================================
    # Subscriptions
    # =========================================================================

    async def subscribe(self, stream_id: int) -> Dict[str, Any]:
        """
        Subscribe to a stream.

        Args:
            stream_id: ID of the stream

        Returns:
            Confirmation message
        """
        return await self.client.request("POST", f"/streams/{stream_id}/subscribe")

    async def unsubscribe(self, stream_id: int) -> Dict[str, Any]:
        """
        Unsubscribe from a stream.

        Args:
            stream_id: ID of the stream

        Returns:
            Confirmation message
        """
        return await self.client.request("DELETE", f"/streams/{stream_id}/subscribe")

    async def list_subscribers(self, stream_id: int) -> List[Dict[str, Any]]:
        """
        List subscribers of a stream.

        Args:
            stream_id: ID of the stream

        Returns:
            List of subscriber details
        """
        return await self.client.request("GET", f"/streams/{stream_id}/subscribers")

    async def update_subscriber(
        self,
        stream_id: int,
        user_id: int,
        can_read: Optional[bool] = None,
        can_write: Optional[bool] = None,
        can_invite: Optional[bool] = None,
        can_manage: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Update a subscriber's permissions.

        Args:
            stream_id: ID of the stream
            user_id: ID of the subscriber
            can_read: Read permission
            can_write: Write permission
            can_invite: Invite permission
            can_manage: Manage permission

        Returns:
            Confirmation message
        """
        payload = {}
        if can_read is not None:
            payload["can_read"] = can_read
        if can_write is not None:
            payload["can_write"] = can_write
        if can_invite is not None:
            payload["can_invite"] = can_invite
        if can_manage is not None:
            payload["can_manage"] = can_manage

        return await self.client.request(
            "PUT",
            f"/streams/{stream_id}/subscribers/{user_id}/permissions",
            json=payload,
        )

    async def remove_subscriber(self, stream_id: int, user_id: int) -> Dict[str, Any]:
        """
        Remove a subscriber from a stream.

        Args:
            stream_id: ID of the stream
            user_id: ID of the subscriber to remove

        Returns:
            Confirmation message
        """
        return await self.client.request(
            "DELETE", f"/streams/{stream_id}/subscribers/{user_id}"
        )

    # =========================================================================
    # Invitations
    # =========================================================================

    async def invite(
        self,
        stream_id: int,
        user_id: int,
        grant_read: bool = True,
        grant_write: bool = False,
        grant_invite: bool = False,
        message: Optional[str] = None,
        expires_in_hours: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Invite a user to a stream.

        Args:
            stream_id: ID of the stream
            user_id: ID of the user to invite
            grant_read: Grant read permission
            grant_write: Grant write permission
            grant_invite: Grant invite permission
            message: Optional invitation message
            expires_in_hours: Hours until invitation expires

        Returns:
            Confirmation message
        """
        payload = {
            "user_id": user_id,
            "grant_read": grant_read,
            "grant_write": grant_write,
            "grant_invite": grant_invite,
        }
        if message is not None:
            payload["message"] = message
        if expires_in_hours is not None:
            payload["expires_in_hours"] = expires_in_hours

        return await self.client.request(
            "POST", f"/streams/{stream_id}/invite", json=payload
        )

    async def list_invitations(self) -> List[Dict[str, Any]]:
        """
        List pending invitations for the current user.

        Returns:
            List of pending invitations
        """
        return await self.client.request("GET", "/streams/invitations")

    async def accept_invitation(self, invitation_id: int) -> Dict[str, Any]:
        """
        Accept a stream invitation.

        Args:
            invitation_id: ID of the invitation

        Returns:
            Confirmation message
        """
        return await self.client.request(
            "POST", f"/streams/invitations/{invitation_id}/accept"
        )

    async def decline_invitation(self, invitation_id: int) -> Dict[str, Any]:
        """
        Decline a stream invitation.

        Args:
            invitation_id: ID of the invitation

        Returns:
            Confirmation message
        """
        return await self.client.request(
            "POST", f"/streams/invitations/{invitation_id}/decline"
        )

    # =========================================================================
    # Publishing
    # =========================================================================

    async def publish(
        self,
        stream_id: int,
        message: str,
        message_type: str = "text",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Publish a message to a stream.

        Args:
            stream_id: ID of the stream
            message: Message content
            message_type: Type of message (e.g., 'text', 'notification', 'alert')
            extra: Optional additional metadata

        Returns:
            Confirmation message
        """
        payload = {
            "message": message,
            "message_type": message_type,
        }
        if extra is not None:
            payload["extra"] = extra

        return await self.client.request(
            "POST", f"/streams/{stream_id}/publish", json=payload
        )


class NotificationAPI:
    """API client for notification operations."""

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def list(
        self,
        viewed: Optional[bool] = None,
        notification_type: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        List notifications for the current user.

        Args:
            viewed: Filter by viewed status (None = all)
            notification_type: Filter by notification type
            limit: Maximum number of results (default 50)
            offset: Number of results to skip (default 0)
            user_id: User ID (admin only, defaults to current user)

        Returns:
            Dict with 'notifications', 'total_count', 'unviewed_count', 'limit', 'offset'
        """
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
        }
        if viewed is not None:
            params["viewed"] = viewed
        if notification_type is not None:
            params["notification_type"] = notification_type
        if user_id is not None:
            params["user_id"] = user_id
        return await self.client.request("GET", "/notifications/", params=params)

    async def get_unviewed_count(
        self,
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Get the count of unviewed notifications.

        Args:
            user_id: User ID (admin only, defaults to current user)

        Returns:
            Dict with 'unviewed_count'
        """
        params: Dict[str, Any] = {}
        if user_id is not None:
            params["user_id"] = user_id
        return await self.client.request("GET", "/notifications/count", params=params)

    async def mark_viewed(
        self,
        notification_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Mark notifications as viewed.

        Args:
            notification_ids: List of notification IDs to mark.
                            If None/empty, marks ALL unviewed notifications.

        Returns:
            Confirmation message
        """
        payload = {
            "notification_ids": notification_ids,
        }
        return await self.client.request("POST", "/notifications/viewed", json=payload)

    async def mark_one_viewed(
        self,
        notification_id: int,
    ) -> Dict[str, Any]:
        """
        Mark a single notification as viewed.

        Args:
            notification_id: ID of the notification

        Returns:
            The updated notification
        """
        return await self.client.request(
            "POST", f"/notifications/{notification_id}/viewed"
        )

    async def delete(
        self,
        notification_id: int,
    ) -> Dict[str, Any]:
        """
        Delete a notification.

        Args:
            notification_id: ID of the notification to delete

        Returns:
            Confirmation message
        """
        return await self.client.request("DELETE", f"/notifications/{notification_id}")


class InviteAPI:
    """API client for invite code management."""

    def __init__(self, client: "TxwtfClient"):
        self.client = client

    async def get_mode(self) -> Dict[str, Any]:
        """
        Get the current invite-only mode status.

        Returns:
            Dict with 'invite_only' boolean
        """
        return await self.client.request("GET", "/invite/mode")

    async def set_mode(self, invite_only: bool) -> Dict[str, Any]:
        """
        Set the invite-only mode status.

        Requires InviteOnlyModeSet permission.

        Args:
            invite_only: True to require invite codes for registration

        Returns:
            Dict with 'invite_only' boolean
        """
        payload = {"invite_only": invite_only}
        return await self.client.request("PUT", "/invite/mode", json=payload)

    async def validate(self, code: str) -> Dict[str, Any]:
        """
        Validate an invite code.

        Args:
            code: The invite code to validate

        Returns:
            Dict with 'valid' boolean and optional 'error' string
        """
        return await self.client.request("GET", f"/invite/validate/{code}")

    async def list_codes(
        self,
        include_inactive: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        List all invite codes created by the current user.

        Requires InviteCodeRead permission.

        Args:
            include_inactive: Include deactivated codes
            limit: Max records to return
            offset: Pagination offset

        Returns:
            Dict with 'codes', 'total_count', 'limit', and 'offset'
        """
        params = {
            "include_inactive": include_inactive,
            "limit": limit,
            "offset": offset,
        }
        return await self.client.request("GET", "/invite/codes", params=params)

    async def create_code(
        self,
        max_uses: Optional[int] = None,
        expires_at: Optional[str] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Create a new invite code.

        Requires InviteCodeCreate permission.

        Args:
            max_uses: Maximum number of times the code can be used
            expires_at: Expiration datetime (ISO format)
            note: Optional note about this code

        Returns:
            The created invite code
        """
        payload: Dict[str, Any] = {}
        if max_uses is not None:
            payload["max_uses"] = max_uses
        if expires_at is not None:
            payload["expires_at"] = expires_at
        if note is not None:
            payload["note"] = note
        return await self.client.request("POST", "/invite/codes", json=payload)

    async def get_code(self, code_id: int) -> Dict[str, Any]:
        """
        Get details of a specific invite code.

        Requires InviteCodeRead permission.

        Args:
            code_id: ID of the invite code

        Returns:
            The invite code details
        """
        return await self.client.request("GET", f"/invite/codes/{code_id}")

    async def invalidate_code(self, code_id: int) -> Dict[str, Any]:
        """
        Invalidate (deactivate) an invite code.

        Requires InviteCodeInvalidate permission.

        Args:
            code_id: ID of the invite code

        Returns:
            The updated invite code
        """
        return await self.client.request("DELETE", f"/invite/codes/{code_id}")

    async def reactivate_code(self, code_id: int) -> Dict[str, Any]:
        """
        Reactivate a deactivated invite code.

        Requires InviteCodeInvalidate permission.

        Args:
            code_id: ID of the invite code

        Returns:
            The updated invite code
        """
        return await self.client.request("POST", f"/invite/codes/{code_id}/reactivate")

    async def get_code_uses(
        self,
        code_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Get the list of users who used a specific invite code.

        Requires InviteCodeRead permission.

        Args:
            code_id: ID of the invite code
            limit: Max records to return
            offset: Pagination offset

        Returns:
            Dict with 'uses', 'total_count', 'limit', and 'offset'
        """
        params = {"limit": limit, "offset": offset}
        return await self.client.request(
            "GET", f"/invite/codes/{code_id}/uses", params=params
        )

    async def get_stats(self) -> Dict[str, Any]:
        """
        Get invite code statistics for the current user.

        Requires InviteCodeRead permission.

        Returns:
            Dict with codes_created, total_uses, active_codes
        """
        return await self.client.request("GET", "/invite/stats")

    async def get_invite_chain(self, user_id: int) -> List[int]:
        """
        Get the invite chain for a user (who invited them, and so on).

        Requires InviteCodeAdmin permission.

        Args:
            user_id: ID of the user

        Returns:
            List of user IDs in the invite chain
        """
        return await self.client.request("GET", f"/invite/chain/{user_id}")

    async def get_invited_users(self, user_id: int) -> List[int]:
        """
        Get list of user IDs invited by a specific user.

        Args:
            user_id: ID of the user

        Returns:
            List of user IDs invited by this user
        """
        return await self.client.request("GET", f"/invite/invited/{user_id}")


# =============================================================================
# Billing & Quota Contracts
# =============================================================================
class BillingAPI:
    """User-facing billing endpoints: SCRIP balance, SKU listing,
    Square-paid SCRIP-pack orders, daily quota contracts, and
    attachment-storage usage / tier upgrade.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # -- Square public config ---------------------------------------------
    async def get_square_public_config(self) -> Dict[str, Any]:
        """Return the browser-safe Square config for the Web Payments SDK.

        Returns ``configured=false`` when no credentials are present and
        ``enabled=false`` when the master kill-switch is off, alongside
        ``application_id``, ``location_id``, ``environment`` and
        ``currency``.
        """
        return await self.client.request("GET", "/billing/square/public-config")

    # -- Scrip balance ----------------------------------------------------
    async def scrip_balance(self) -> Dict[str, Any]:
        """Return the caller's SCRIP balance + projected runway days."""
        return await self.client.request("GET", "/billing/scrip/balance")

    # -- SKU listing ------------------------------------------------------
    async def list_skus(self, kind: Optional[str] = None) -> Dict[str, Any]:
        """List enabled SKUs available for purchase or contract.

        Args:
            kind: Optional SKU kind filter (e.g. ``"SCRIP_PACK"``,
                ``"QUOTA_USER_ATTACHMENT"``).
        """
        path = "/billing/skus"
        if kind is not None:
            path = f"{path}?kind={kind}"
        return await self.client.request("GET", path)

    # -- Orders (Square-paid SCRIP packs) ---------------------------------
    async def create_order(self, sku_code: str) -> Dict[str, Any]:
        """Create a draft order for a SCRIP-pack SKU."""
        return await self.client.request(
            "POST", "/billing/orders", json={"sku_code": sku_code}
        )

    async def pay_order(
        self,
        order_id: int,
        source_id: str,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pay an order with a Square nonce / source token.

        Args:
            order_id: ID returned from :meth:`create_order`.
            source_id: Square Web Payments SDK nonce.
            note: Optional payment note.
        """
        body: Dict[str, Any] = {"source_id": source_id}
        if note is not None:
            body["note"] = note
        return await self.client.request(
            "POST", f"/billing/orders/{order_id}/pay", json=body
        )

    # -- Quota contracts --------------------------------------------------
    async def list_contracts(self) -> Dict[str, Any]:
        """List the caller's quota contracts."""
        return await self.client.request("GET", "/billing/contracts")

    async def create_contract(
        self,
        sku_code: str,
        email_address_id: Optional[int] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Enroll the caller in a daily quota contract."""
        body: Dict[str, Any] = {"sku_code": sku_code}
        if email_address_id is not None:
            body["email_address_id"] = email_address_id
        if params is not None:
            body["params"] = params
        return await self.client.request("POST", "/billing/contracts", json=body)

    async def cancel_contract(self, contract_id: int) -> Dict[str, Any]:
        """Cancel one of the caller's contracts."""
        return await self.client.request(
            "POST", f"/billing/contracts/{contract_id}/cancel"
        )

    async def resume_contract(self, contract_id: int) -> Dict[str, Any]:
        """Resume one of the caller's previously-cancelled contracts."""
        return await self.client.request(
            "POST", f"/billing/contracts/{contract_id}/resume"
        )

    async def change_contract_sku(
        self, contract_id: int, sku_code: str
    ) -> Dict[str, Any]:
        """Re-price an existing contract to a different SKU of the
        same kind (used to upgrade or downgrade quota tier)."""
        return await self.client.request(
            "POST",
            f"/billing/contracts/{contract_id}/change-sku",
            json={"sku_code": sku_code},
        )

    # -- Attachment storage quota -----------------------------------------
    async def attachment_usage(self) -> Dict[str, Any]:
        """Report the caller's current attachment storage usage and the
        projected daily SCRIP charge under their attachment quota
        contract."""
        return await self.client.request("GET", "/billing/attachments/usage")

    async def attachment_upgrade(self, sku_code: str) -> Dict[str, Any]:
        """Switch the caller's attachment quota contract to a different
        ``QUOTA_USER_ATTACHMENT`` SKU."""
        return await self.client.request(
            "POST",
            "/billing/attachments/upgrade",
            json={"sku_code": sku_code},
        )


# =============================================================================
# Admin Billing
# =============================================================================
class AdminBillingAPI:
    """Admin billing endpoints: SKU CRUD, scrip pricing control,
    refunds with claw-back, force-cancel/resume contracts, run-now
    charges, Square config + catalog sync, and the per-user
    attachment-storage usage report. All endpoints require the
    ``BillingAdmin`` permission.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # -- SKU CRUD ---------------------------------------------------------
    async def list_skus(self) -> Dict[str, Any]:
        """List all SKUs (including disabled ones)."""
        return await self.client.request("GET", "/admin/billing/skus")

    async def upsert_sku(
        self,
        code: str,
        kind: str,
        name: str,
        description: Optional[str] = None,
        price_cents: Optional[int] = None,
        currency: str = "USD",
        daily_scrip_cost: Optional[str] = None,
        scrip_amount: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        """Create or update a SKU at ``code``."""
        body: Dict[str, Any] = {
            "code": code,
            "kind": kind,
            "name": name,
            "currency": currency,
            "enabled": enabled,
        }
        if description is not None:
            body["description"] = description
        if price_cents is not None:
            body["price_cents"] = price_cents
        if daily_scrip_cost is not None:
            body["daily_scrip_cost"] = str(daily_scrip_cost)
        if scrip_amount is not None:
            body["scrip_amount"] = str(scrip_amount)
        if config is not None:
            body["config"] = config
        return await self.client.request(
            "PUT", f"/admin/billing/skus/{code}", json=body
        )

    async def disable_sku(self, code: str) -> None:
        """Soft-delete (disable) the SKU at ``code``."""
        await self.client.request("DELETE", f"/admin/billing/skus/{code}")

    # -- Scrip pricing ----------------------------------------------------
    async def get_scrip_rate(self) -> Dict[str, Any]:
        """Return the current ``cents_per_scrip`` and ``grace_days``."""
        return await self.client.request("GET", "/admin/billing/scrip-rate")

    async def set_scrip_rate(
        self,
        cents_per_scrip: Optional[int] = None,
        grace_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Update SCRIP USD rate and/or contract grace days."""
        body: Dict[str, Any] = {}
        if cents_per_scrip is not None:
            body["cents_per_scrip"] = int(cents_per_scrip)
        if grace_days is not None:
            body["grace_days"] = int(grace_days)
        return await self.client.request("PUT", "/admin/billing/scrip-rate", json=body)

    async def get_scrip_reserve(self) -> Dict[str, Any]:
        """Return the SCRIP reserve account balance and USD-cent
        equivalent."""
        return await self.client.request("GET", "/admin/billing/scrip-reserve")

    # -- Refunds ----------------------------------------------------------
    async def refund(
        self,
        order_id: int,
        amount_cents: int,
        reason: Optional[str] = None,
        claw_back_scrip: bool = True,
    ) -> Dict[str, Any]:
        """Refund a paid order via Square, with optional SCRIP
        claw-back."""
        body: Dict[str, Any] = {
            "order_id": int(order_id),
            "amount_cents": int(amount_cents),
            "claw_back_scrip": bool(claw_back_scrip),
        }
        if reason is not None:
            body["reason"] = reason
        return await self.client.request("POST", "/admin/billing/refund", json=body)

    # -- Contracts (admin override) ---------------------------------------
    async def list_contracts(
        self,
        user_id: Optional[int] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List contracts with optional user / status filters."""
        params: List[str] = []
        if user_id is not None:
            params.append(f"user_id={int(user_id)}")
        if status is not None:
            params.append(f"status={status}")
        path = "/admin/billing/contracts"
        if params:
            path = f"{path}?{'&'.join(params)}"
        return await self.client.request("GET", path)

    async def cancel_contract(self, contract_id: int) -> Dict[str, Any]:
        """Force-cancel any contract."""
        return await self.client.request(
            "POST", f"/admin/billing/contracts/{contract_id}/cancel"
        )

    async def resume_contract(self, contract_id: int) -> Dict[str, Any]:
        """Force-resume any cancelled contract."""
        return await self.client.request(
            "POST", f"/admin/billing/contracts/{contract_id}/resume"
        )

    async def charge_contract_now(self, contract_id: int) -> Dict[str, Any]:
        """Run a single-contract daily charge immediately."""
        return await self.client.request(
            "POST", f"/admin/billing/contracts/{contract_id}/charge-now"
        )

    async def charge_all_contracts(self) -> Dict[str, Any]:
        """Run the full daily quota-contract charge sweep now."""
        return await self.client.request("POST", "/admin/billing/contracts/charge-all")

    # -- Square config + health -------------------------------------------
    async def get_square_config(self) -> Dict[str, Any]:
        return await self.client.request("GET", "/admin/billing/square/config")

    async def update_square_config(
        self,
        application_id: Optional[str] = None,
        access_token: Optional[str] = None,
        location_id: Optional[str] = None,
        webhook_signature_key: Optional[str] = None,
        environment: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if application_id is not None:
            body["application_id"] = application_id
        if access_token is not None:
            body["access_token"] = access_token
        if location_id is not None:
            body["location_id"] = location_id
        if webhook_signature_key is not None:
            body["webhook_signature_key"] = webhook_signature_key
        if environment is not None:
            body["environment"] = environment
        return await self.client.request(
            "PUT", "/admin/billing/square/config", json=body
        )

    async def list_square_locations(self) -> Dict[str, Any]:
        return await self.client.request("GET", "/admin/billing/square/locations")

    async def square_health(self) -> Dict[str, Any]:
        return await self.client.request("GET", "/admin/billing/square/health")

    # -- Square catalog sync ----------------------------------------------
    async def sync_sku_to_square(self, code: str) -> Dict[str, Any]:
        """Push a local SKU to Square's catalog (idempotent)."""
        return await self.client.request(
            "POST", f"/admin/billing/skus/{code}/square/sync"
        )

    async def import_skus_from_square(
        self, create_missing: bool = False
    ) -> Dict[str, Any]:
        """Pull catalog items from Square and reconcile against local
        SKUs."""
        return await self.client.request(
            "POST",
            "/admin/billing/square/import",
            json={"create_missing": bool(create_missing)},
        )

    # -- Attachment storage usage report ----------------------------------
    async def attachment_usage(
        self,
        user_id: Optional[int] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Per-user attachment storage usage + projected daily SCRIP
        charge."""
        params: List[str] = [f"limit={int(limit)}"]
        if user_id is not None:
            params.append(f"user_id={int(user_id)}")
        path = f"/admin/billing/attachments/usage?{'&'.join(params)}"
        return await self.client.request("GET", path)


class E2EEAPI:
    """End-to-end-encryption key directory, backup, and encrypted DMs.

    Raw transport wrappers over the ``/e2ee/*`` API surface (see
    docs/roadmap/E2EE.md). These provide API parity so scripts, tests, and
    bots can drive the zero-knowledge key directory, passphrase-wrapped key
    backup, encrypted direct messages, and cross-domain (federated) encrypted
    DMs. The heavy client-side crypto (X3DH / Double Ratchet / Argon2id backup)
    lives in txwtf-spa's ``web/js/e2ee.js`` (cy-pca/txwtf-spa); this client transports the resulting
    opaque public keys and ciphertext only — it never derives a private key.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    @staticmethod
    def _device(device_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """``device_id`` as the query parameter the DM calls take.

        None is device 1's view, as for single-device clients.
        """
        return {"device_id": int(device_id)} if device_id is not None else None

    # -- Key directory ----------------------------------------------------

    async def publish_keys(
        self,
        identity_key_ed25519: str,
        identity_key_x25519: str,
        signed_prekey: Dict[str, Any],
        registration_id: int = 0,
        one_time_prekeys: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Publish / rotate the caller's E2EE public keys.

        Args:
            identity_key_ed25519: Base64 32-byte Ed25519 identity public key.
            identity_key_x25519: Base64 32-byte X25519 identity public key.
            signed_prekey: ``{"key_id": int, "public_key": b64,
                "signature": b64}``.
            registration_id: Integer registration id (detects identity reset).
            one_time_prekeys: List of ``{"key_id": int, "public_key": b64}``.

        Returns:
            ``{"published": True, "available_one_time_prekeys": int}``.
        """
        body: Dict[str, Any] = {
            "identity_key_ed25519": identity_key_ed25519,
            "identity_key_x25519": identity_key_x25519,
            "registration_id": registration_id,
            "signed_prekey": signed_prekey,
            "one_time_prekeys": one_time_prekeys or [],
        }
        return await self.client.request("POST", "/e2ee/keys", json=body)

    async def add_one_time_prekeys(
        self,
        one_time_prekeys: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Replenish the caller's one-time prekey pool.

        Args:
            one_time_prekeys: List of ``{"key_id": int, "public_key": b64}``.

        Returns:
            ``{"added": int, "available_one_time_prekeys": int}``.
        """
        return await self.client.request(
            "POST",
            "/e2ee/keys/one-time",
            json={"one_time_prekeys": one_time_prekeys},
        )

    async def get_my_keys(self) -> Dict[str, Any]:
        """Return the caller's own published public keys (no OPK consumption)."""
        return await self.client.request("GET", "/e2ee/keys/me")

    async def get_prekey_bundle(self, username: str) -> Dict[str, Any]:
        """Fetch a local user's X3DH prekey bundle (consumes one one-time prekey)."""
        return await self.client.request("GET", f"/e2ee/keys/{username}")

    async def get_identity_keys(self, user_id: int) -> Dict[str, Any]:
        """Return a local user's published identity keys by user id.

        No prekeys and no OPK consumption: for checking that an X3DH
        initiator's identity is the sender's published one.
        """
        return await self.client.request("GET", f"/e2ee/keys/identity/{int(user_id)}")

    # -- Passphrase-wrapped private-key backup ----------------------------

    async def put_backup(
        self,
        ciphertext: str,
        kdf_salt: str,
        nonce: str,
        kdf: str = "argon2id",
        kdf_params: Optional[Dict[str, Any]] = None,
        version: int = 1,
    ) -> Dict[str, Any]:
        """Store the caller's passphrase-wrapped private-key backup blob.

        The server holds only opaque ciphertext + public KDF params; it can
        never derive the key. ``version`` is the blob's format: 1 (identity
        and SPK) or 2 (account key and box key, multi-device).
        """
        body: Dict[str, Any] = {
            "ciphertext": ciphertext,
            "kdf": kdf,
            "kdf_salt": kdf_salt,
            "kdf_params": kdf_params or {},
            "nonce": nonce,
            "version": version,
        }
        return await self.client.request("PUT", "/e2ee/backup", json=body)

    async def get_backup(self) -> Dict[str, Any]:
        """Return the caller's passphrase-wrapped private-key backup blob."""
        return await self.client.request("GET", "/e2ee/backup")

    async def delete_backup(self) -> Dict[str, Any]:
        """Delete the caller's private-key backup blob."""
        return await self.client.request("DELETE", "/e2ee/backup")

    # -- Encrypted direct messages (local) --------------------------------

    async def encrypt_conversation(
        self, conversation_id: int, device_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Cut a conversation over to end-to-end-encrypted mode (idempotent)."""
        return await self.client.request(
            "POST",
            f"/e2ee/dm/conversations/{conversation_id}/encrypt",
            params=self._device(device_id),
        )

    async def send_message(
        self,
        conversation_id: int,
        ciphertext: str,
        recipient_keys: List[Dict[str, Any]],
        algorithm: str = "dr-v1",
        envelope: Optional[str] = None,
        price_scrip: Optional[Union[str, Decimal]] = None,
        expires_in: Optional[int] = None,
        device_id: Optional[int] = None,
        unreachable: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Send an end-to-end-encrypted direct message.

        Args:
            conversation_id: The conversation to send into (auto-encrypts on
                first encrypted send).
            ciphertext: Opaque client-encrypted message body.
            recipient_keys: One entry per other participant:
                ``{"recipient": id|username, "wrapped_key": b64,
                "header": b64}``. For ``dr-v2``, one per device, with
                ``device_id`` and ``algorithm`` (``dr-v2``, or ``dr-v1`` plus
                ``envelope`` for a v1 device 1), including the sender's own
                other devices.
            algorithm: Ratchet algorithm tag (default ``dr-v1``).
            envelope: Optional opaque envelope blob.
            price_scrip: Optional paid-content price (gates wrapped-key release).
            expires_in: Optional disappearing-message TTL in seconds.
            device_id: The sending device; required for ``dr-v2``.
            unreachable: ``dr-v2`` only: participants with no ``dr-v2``
                device who get no key.

        A ``dr-v2`` send whose keys don't cover the devices raises
        ``httpx.HTTPStatusError`` with 409; its JSON body has ``missing``
        and ``extra``.
        """
        body: Dict[str, Any] = {
            "ciphertext": ciphertext,
            "recipient_keys": recipient_keys,
            "algorithm": algorithm,
        }
        if envelope is not None:
            body["envelope"] = envelope
        if price_scrip is not None:
            body["price_scrip"] = str(price_scrip)
        if expires_in is not None:
            body["expires_in"] = int(expires_in)
        if unreachable is not None:
            body["unreachable"] = [int(u) for u in unreachable]
        return await self.client.request(
            "POST",
            f"/e2ee/dm/conversations/{conversation_id}/messages",
            json=body,
            params=self._device(device_id),
        )

    async def send_group_message(
        self,
        conversation_id: int,
        ciphertext: str,
        recipient_keys: List[Dict[str, Any]],
        algorithm: str = "grp-dr-v1",
        envelope: Optional[str] = None,
        price_scrip: Optional[Union[str, Decimal]] = None,
        expires_in: Optional[int] = None,
        device_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Send an end-to-end-encrypted group message (sender fan-out).

        Thin convenience wrapper over :meth:`send_message` that defaults the
        algorithm tag to ``grp-dr-v1``. The single message body is encrypted
        once under a random content key; ``recipient_keys`` must carry that
        content key wrapped once per *other* active participant
        (``{"recipient": id|username, "wrapped_key": b64, "header": b64}``).
        The server validates the set covers exactly the other participants.
        """
        return await self.send_message(
            conversation_id,
            ciphertext,
            recipient_keys,
            algorithm=algorithm,
            envelope=envelope,
            price_scrip=price_scrip,
            expires_in=expires_in,
            device_id=device_id,
        )

    async def list_messages(
        self,
        conversation_id: int,
        limit: int = 50,
        before_id: Optional[int] = None,
        device_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """List encrypted messages (newest first) for the caller.

        With ``device_id`` each message carries that device's key, and
        ``for_other_device`` when only the caller's other devices have one.
        """
        params: Dict[str, Any] = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        params.update(self._device(device_id) or {})
        return await self.client.request(
            "GET",
            f"/e2ee/dm/conversations/{conversation_id}/messages",
            params=params,
        )

    async def get_message_key(
        self, message_id: int, device_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Return the caller's wrapped key + header for a message, if released."""
        return await self.client.request(
            "GET",
            f"/e2ee/dm/messages/{message_id}/key",
            params=self._device(device_id),
        )

    async def unlock_message(
        self, message_id: int, device_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Pay to unlock a paid encrypted DM, releasing all the caller's keys.

        The key returned is ``device_id``'s (device 1's when None).
        """
        return await self.client.request(
            "POST",
            f"/e2ee/dm/messages/{message_id}/unlock",
            params=self._device(device_id),
        )

    async def mark_messages_read(
        self,
        conversation_id: int,
        device_id: Optional[int] = None,
        up_to_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record read receipts for one device (device 1 when None).

        Returns ``{"conversation_id", "device_id", "marked"}``.
        """
        body: Dict[str, Any] = {}
        if up_to_id is not None:
            body["up_to_id"] = int(up_to_id)
        return await self.client.request(
            "POST",
            f"/e2ee/dm/conversations/{conversation_id}/read",
            json=body,
            params=self._device(device_id),
        )

    async def add_message_keys(
        self,
        keys: List[Dict[str, Any]],
        device_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Add ``rewrap-v2`` keys for the caller's own devices.

        Args:
            keys: ``{"message_id": int, "device_id": int, "wrapped_key": b64,
                "header": b64}`` entries: a message's content key boxed for
                one of the caller's active ``dr-v2`` devices.
            device_id: The device doing the re-wrapping, if it names itself.

        Returns:
            ``{"added": [...], "skipped": [...]}``; a device that already
            has a key for a message is skipped.
        """
        return await self.client.request(
            "POST",
            "/e2ee/dm/messages/keys",
            json={"keys": keys},
            params=self._device(device_id),
        )

    # -- Cross-domain (federated) encrypted DMs ---------------------------

    async def get_remote_prekey_bundle(self, address: str) -> Dict[str, Any]:
        """Fetch a remote user's X3DH prekey bundle from their home domain.

        Args:
            address: Full ``user@domain`` address whose domain is a peer.
        """
        return await self.client.request("GET", f"/e2ee/keys/remote/{address}")

    async def send_federated_message(
        self,
        to: str,
        ciphertext: str,
        wrapped_key: str,
        header: Optional[str] = None,
        algorithm: str = "dr-v1",
        conversation_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Relay an opaque encrypted DM to a remote recipient's home domain.

        Args:
            to: Remote ``user@domain`` recipient address.
            ciphertext: Opaque client-encrypted message body.
            wrapped_key: Content key wrapped to the recipient's ratchet.
            header: Optional base64 ratchet header.
            algorithm: Ratchet algorithm tag (default ``dr-v1``).
            conversation_ref: Optional opaque correlation tag.
        """
        body: Dict[str, Any] = {
            "to": to,
            "ciphertext": ciphertext,
            "wrapped_key": wrapped_key,
            "algorithm": algorithm,
        }
        if header is not None:
            body["header"] = header
        if conversation_ref is not None:
            body["conversation_ref"] = conversation_ref
        return await self.client.request("POST", "/e2ee/dm/federated", json=body)

    async def list_federated_messages(
        self,
        direction: Optional[str] = None,
        limit: int = 50,
        before_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """List the caller's federated encrypted DMs (newest first).

        Args:
            direction: ``"in"``, ``"out"``, or ``None`` for both.
            limit: Max messages to return.
            before_id: Cursor for pagination.
        """
        params: Dict[str, Any] = {"limit": limit}
        if direction is not None:
            params["direction"] = direction
        if before_id is not None:
            params["before_id"] = before_id
        return await self.client.request("GET", "/e2ee/dm/federated", params=params)


# =============================================================================
# Email server settings and connection tests (admin)
# =============================================================================
class EmailAPI:
    """Admin email configuration and connection tests.

    Wraps the ``/email`` router: read/update SMTP+IMAP settings and run
    SMTP/IMAP connection and end-to-end send tests. All endpoints require
    admin email permissions.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    async def get_settings(self) -> Dict[str, Any]:
        """Get email server settings (SMTP/IMAP)."""
        return await self.client.request("GET", "/email/settings")

    async def update_settings(
        self,
        email_enabled: Optional[bool] = None,
        smtp_host: Optional[str] = None,
        smtp_port: Optional[int] = None,
        smtp_username: Optional[str] = None,
        smtp_password: Optional[str] = None,
        smtp_use_tls: Optional[bool] = None,
        smtp_use_ssl: Optional[bool] = None,
        smtp_from_address: Optional[str] = None,
        smtp_from_name: Optional[str] = None,
        imap_host: Optional[str] = None,
        imap_port: Optional[int] = None,
        imap_username: Optional[str] = None,
        imap_password: Optional[str] = None,
        imap_use_ssl: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update email server settings. Only provided fields are changed."""
        payload: Dict[str, Any] = {}
        for key, value in (
            ("email_enabled", email_enabled),
            ("smtp_host", smtp_host),
            ("smtp_port", smtp_port),
            ("smtp_username", smtp_username),
            ("smtp_password", smtp_password),
            ("smtp_use_tls", smtp_use_tls),
            ("smtp_use_ssl", smtp_use_ssl),
            ("smtp_from_address", smtp_from_address),
            ("smtp_from_name", smtp_from_name),
            ("imap_host", imap_host),
            ("imap_port", imap_port),
            ("imap_username", imap_username),
            ("imap_password", imap_password),
            ("imap_use_ssl", imap_use_ssl),
        ):
            if value is not None:
                payload[key] = value
        return await self.client.request("PUT", "/email/settings", json=payload)

    async def test_smtp(self) -> Dict[str, Any]:
        """Test the configured SMTP connection."""
        return await self.client.request("POST", "/email/test/smtp")

    async def test_imap(self) -> Dict[str, Any]:
        """Test the configured IMAP connection."""
        return await self.client.request("POST", "/email/test/imap")

    async def send_test_email(self, to_address: str) -> Dict[str, Any]:
        """Send a test email to verify end-to-end SMTP delivery."""
        return await self.client.request(
            "POST", "/email/test/send", json={"to_address": to_address}
        )


# =============================================================================
# Encrypted media store (envelope-encrypted media + per-recipient key grants)
# =============================================================================
class MediaStoreAPI:
    """Encrypted media store: envelope-encrypted blobs with per-recipient
    key grants (see docs/WALLET_INTEGRATION.md / media_store).

    The server stores only opaque ciphertext plus non-secret metadata and the
    per-grantee *sealed* content-encryption keys (CEKs); it never sees a
    plaintext blob or an unsealed CEK. The client is responsible for the
    envelope crypto (produce ciphertext, self-wrap the CEK, and seal a copy of
    the CEK to each grantee's identity key) — this sub-client only transports
    the resulting opaque values.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    def _auth_headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.client.token:
            headers["Authorization"] = f"Bearer {self.client.token}"
        return headers

    async def upload(
        self,
        ciphertext: bytes,
        original_name: str,
        checksum_sha256: str,
        encryption_algorithm: str,
        encryption_nonce: str,
        self_wrapped_cek: str,
        grantee_identity_key_id: Optional[str] = None,
        description: Optional[str] = None,
        filename: str = "encrypted.bin",
    ) -> Dict[str, Any]:
        """Upload encrypted media ciphertext and register the owner self-grant.

        Requires MediaStoreUploadAsUser permission.

        Args:
            ciphertext: The opaque encrypted blob bytes.
            original_name: Original (pre-encryption) file name for display.
            checksum_sha256: Hex SHA-256 of the ciphertext (integrity check).
            encryption_algorithm: Non-secret AEAD tag (e.g. ``xchacha20poly1305``).
            encryption_nonce: Non-secret base64 nonce used for the blob.
            self_wrapped_cek: The owner's own sealed copy of the CEK.
            grantee_identity_key_id: Optional owner identity-key id the CEK is
                sealed to.
            description: Optional description.
            filename: Opaque upload filename for the multipart part.

        Returns:
            Object metadata (id, owner_user_id, original_name, file_size,
            checksum_sha256, encryption_algorithm, encryption_nonce,
            cek_version).
        """
        files = {"file": (filename, ciphertext, "application/octet-stream")}
        data: Dict[str, Any] = {
            "original_name": original_name,
            "checksum_sha256": checksum_sha256,
            "encryption_algorithm": encryption_algorithm,
            "encryption_nonce": encryption_nonce,
            "self_wrapped_cek": self_wrapped_cek,
        }
        if grantee_identity_key_id is not None:
            data["grantee_identity_key_id"] = grantee_identity_key_id
        if description is not None:
            data["description"] = description
        response = await self.client.client.post(
            "/media/encrypted",
            headers=self._auth_headers(),
            files=files,
            data=data,
        )
        response.raise_for_status()
        return response.json()

    async def get_meta(self, object_id: int) -> Dict[str, Any]:
        """Return non-secret metadata for an object (owner or any grantee)."""
        return await self.client.request("GET", f"/media/encrypted/{object_id}/meta")

    async def get_my_grant(self, object_id: int) -> Dict[str, Any]:
        """Return the caller's own sealed CEK for the current version.

        Returns ``wrapped_cek``, ``wrap_algorithm``, ``cek_version``,
        ``encryption_algorithm``, ``encryption_nonce`` and
        ``grantee_identity_key_id`` — enough to unseal the CEK and decrypt the
        blob fetched via :meth:`download`.
        """
        return await self.client.request("GET", f"/media/encrypted/{object_id}/grant")

    async def download(self, object_id: int) -> bytes:
        """Download the raw ciphertext (owner or a current-version grantee).

        Requires MediaStoreReadAsUser permission. The caller decrypts using the
        CEK recovered from :meth:`get_my_grant`.
        """
        response = await self.client.client.get(
            f"/media/encrypted/{object_id}",
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        return response.content

    async def add_grants(
        self, object_id: int, grants: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Grant one or more viewers access at the current CEK version (owner).

        Args:
            object_id: The media object to grant.
            grants: One entry per viewer:
                ``{"grantee": "user:8", "wrapped_cek": "<b64>",
                "grantee_identity_key_id": "...", "grantee_domain": null}``.
                Federated grantees (``user@domain``) are relayed to their home
                domain over the signed S2S transport.

        Returns:
            ``{"added": [...], "federated_dispatched": [...]?}``.
        """
        return await self.client.request(
            "POST", f"/media/encrypted/{object_id}/grants", json={"grants": grants}
        )

    async def list_grants(self, object_id: int) -> Dict[str, Any]:
        """List grants at the current CEK version (owner only)."""
        return await self.client.request("GET", f"/media/encrypted/{object_id}/grants")

    async def revoke_grant(self, object_id: int, grantee: str) -> Dict[str, Any]:
        """Revoke a viewer's grants (owner only). Follow with :meth:`rotate`.

        Args:
            object_id: The media object.
            grantee: Grantee actor string (e.g. ``user:8`` or ``user@domain``).
        """
        return await self.client.request(
            "DELETE", f"/media/encrypted/{object_id}/grants/{grantee}"
        )

    async def rotate(
        self,
        object_id: int,
        ciphertext: bytes,
        checksum_sha256: str,
        encryption_algorithm: str,
        encryption_nonce: str,
        grants: List[Dict[str, Any]],
        filename: str = "encrypted.bin",
    ) -> Dict[str, Any]:
        """Rotate the CEK: re-upload ciphertext and re-issue all grants.

        Requires MediaStoreUploadAsUser permission.

        Args:
            object_id: The media object to rotate.
            ciphertext: New ciphertext bytes (re-encrypted under the new CEK).
            checksum_sha256: Hex SHA-256 of the new ciphertext.
            encryption_algorithm: Non-secret AEAD tag for the new blob.
            encryption_nonce: Non-secret base64 nonce for the new blob.
            grants: Full grant list for the new version. MUST include the
                owner's own self-grant (``user:<owner_id>``).
            filename: Opaque upload filename for the multipart part.

        Returns:
            Updated object metadata (with bumped ``cek_version``).
        """
        files = {"file": (filename, ciphertext, "application/octet-stream")}
        data: Dict[str, Any] = {
            "checksum_sha256": checksum_sha256,
            "encryption_algorithm": encryption_algorithm,
            "encryption_nonce": encryption_nonce,
            "grants": json.dumps(grants),
        }
        response = await self.client.client.post(
            f"/media/encrypted/{object_id}/rotate",
            headers=self._auth_headers(),
            files=files,
            data=data,
        )
        response.raise_for_status()
        return response.json()

    async def delete(self, object_id: int) -> Dict[str, Any]:
        """Delete an encrypted media object and all its grants (owner only)."""
        return await self.client.request("DELETE", f"/media/encrypted/{object_id}")

    # -- Federated inbound grants -----------------------------------------
    async def list_federated_grants(self) -> Dict[str, Any]:
        """List encrypted media objects a remote owner has shared with me."""
        return await self.client.request("GET", "/media/encrypted/federated")

    async def get_federated_grant(self, grant_id: int) -> Dict[str, Any]:
        """Return an inbound federated grant's metadata + sealed CEK.

        Open ``wrapped_cek`` locally and fetch the ciphertext via
        :meth:`download_federated_blob` to decrypt.
        """
        return await self.client.request(
            "GET", f"/media/encrypted/federated/{grant_id}"
        )

    async def download_federated_blob(self, grant_id: int) -> bytes:
        """Pull the ciphertext for a federated grant from its origin domain."""
        response = await self.client.client.get(
            f"/media/encrypted/federated/{grant_id}/blob",
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        return response.content


# =============================================================================
# Admin: federation web-of-trust, peering, value transfer, messaging & search
# =============================================================================
class AdminFederationAPI:
    """Federation admin surface (mounted at ``/admin/federation``).

    Wraps the instance federation settings, peer management, web-of-trust
    edges, path-vector routing, network health, cross-domain value transfer /
    reserves / swap-rates, and the network-messaging and federated-search
    resource-limit settings. All endpoints require the appropriate federation
    admin permissions.
    """

    _P = "/admin/federation"

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # -- Instance settings ------------------------------------------------
    async def get_settings(self) -> Dict[str, Any]:
        """Return this instance's federation settings + signing key info."""
        return await self.client.request("GET", f"{self._P}/settings")

    async def update_settings(
        self,
        enabled: Optional[bool] = None,
        local_domain: Optional[str] = None,
        peering_policy: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update instance federation settings.

        Args:
            enabled: Master federation on/off switch.
            local_domain: This instance's canonical federation domain.
            peering_policy: Inbound policy: ``open`` | ``allowlist`` | ``closed``.
        """
        body: Dict[str, Any] = {}
        if enabled is not None:
            body["enabled"] = enabled
        if local_domain is not None:
            body["local_domain"] = local_domain
        if peering_policy is not None:
            body["peering_policy"] = peering_policy
        return await self.client.request("PUT", f"{self._P}/settings", json=body)

    # -- Peers ------------------------------------------------------------
    async def list_peers(self, status: Optional[str] = None) -> Dict[str, Any]:
        """List known peers, optionally filtered by status."""
        params: Dict[str, Any] = {}
        if status is not None:
            params["status"] = status
        return await self.client.request(
            "GET", f"{self._P}/peers", params=params or None
        )

    async def create_peer(
        self,
        domain: str,
        base_trust: Optional[str] = None,
        status: Optional[str] = None,
        peering_policy: Optional[str] = None,
        federation_base_url: Optional[str] = None,
        public_key: Optional[str] = None,
        public_key_id: Optional[str] = None,
        subscribed_categories: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Register a new peer domain.

        Args:
            domain: The peer's federation domain.
            base_trust: Baseline trust as a ``0..1`` decimal string.
            status: ``pending`` | ``active`` | ``suspended`` | ``blocked``.
            peering_policy: ``push+pull`` | ``pull-only`` | ``suspended``.
            federation_base_url: Override base URL for the peer's S2S API.
            public_key: The peer's signing public key.
            public_key_id: The peer's signing key id.
            subscribed_categories: Comma-separated category subscriptions.
        """
        body: Dict[str, Any] = {"domain": domain}
        if base_trust is not None:
            body["base_trust"] = base_trust
        if status is not None:
            body["status"] = status
        if peering_policy is not None:
            body["peering_policy"] = peering_policy
        if federation_base_url is not None:
            body["federation_base_url"] = federation_base_url
        if public_key is not None:
            body["public_key"] = public_key
        if public_key_id is not None:
            body["public_key_id"] = public_key_id
        if subscribed_categories is not None:
            body["subscribed_categories"] = subscribed_categories
        return await self.client.request("POST", f"{self._P}/peers", json=body)

    async def get_peer(self, domain: str) -> Dict[str, Any]:
        """Return a peer's detail plus its trust breakdown."""
        return await self.client.request("GET", f"{self._P}/peers/{domain}")

    async def update_peer(
        self,
        domain: str,
        status: Optional[str] = None,
        base_trust: Optional[str] = None,
        peering_policy: Optional[str] = None,
        federation_base_url: Optional[str] = None,
        public_key: Optional[str] = None,
        public_key_id: Optional[str] = None,
        subscribed_categories: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update a peer's mutable fields (recomputes effective trust)."""
        body: Dict[str, Any] = {}
        if status is not None:
            body["status"] = status
        if base_trust is not None:
            body["base_trust"] = base_trust
        if peering_policy is not None:
            body["peering_policy"] = peering_policy
        if federation_base_url is not None:
            body["federation_base_url"] = federation_base_url
        if public_key is not None:
            body["public_key"] = public_key
        if public_key_id is not None:
            body["public_key_id"] = public_key_id
        if subscribed_categories is not None:
            body["subscribed_categories"] = subscribed_categories
        return await self.client.request(
            "PATCH", f"{self._P}/peers/{domain}", json=body
        )

    async def delete_peer(self, domain: str) -> None:
        """Delete a peer."""
        return await self.client.request("DELETE", f"{self._P}/peers/{domain}")

    async def probe_peer(self, domain: str) -> Dict[str, Any]:
        """Probe a peer's federation endpoint and record the outcome."""
        return await self.client.request("POST", f"{self._P}/peers/{domain}/probe")

    async def subscribe_peer(self, domain: str) -> Dict[str, Any]:
        """Send (or refresh) this server's feed subscription to a peer now."""
        return await self.client.request("POST", f"{self._P}/peers/{domain}/subscribe")

    async def sync_peer(self, domain: str) -> Dict[str, Any]:
        """Subscribe to a peer and pull the public posts we are missing now."""
        return await self.client.request("POST", f"{self._P}/peers/{domain}/sync")

    async def report_peer_abuse(self, domain: str, count: int = 1) -> Dict[str, Any]:
        """Record ``count`` abuse reports against a peer (lowers trust)."""
        return await self.client.request(
            "POST", f"{self._P}/peers/{domain}/abuse", json={"count": count}
        )

    async def report_peer_rate_violation(self, domain: str) -> Dict[str, Any]:
        """Record a rate-limit violation against a peer (lowers trust)."""
        return await self.client.request(
            "POST", f"{self._P}/peers/{domain}/rate-violation"
        )

    # -- Web of trust -----------------------------------------------------
    async def list_trust_edges(
        self,
        from_domain: Optional[str] = None,
        to_domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List asserted trust edges, optionally filtered by endpoint."""
        params: Dict[str, Any] = {}
        if from_domain is not None:
            params["from_domain"] = from_domain
        if to_domain is not None:
            params["to_domain"] = to_domain
        return await self.client.request(
            "GET", f"{self._P}/trust/edges", params=params or None
        )

    async def upsert_trust_edge(
        self, from_domain: str, to_domain: str, asserted_trust: str
    ) -> Dict[str, Any]:
        """Create or update a directed trust edge.

        Args:
            from_domain: The asserting domain.
            to_domain: The trusted domain.
            asserted_trust: Trust value as a ``0..1`` decimal string.
        """
        return await self.client.request(
            "PUT",
            f"{self._P}/trust/edges",
            json={
                "from_domain": from_domain,
                "to_domain": to_domain,
                "asserted_trust": asserted_trust,
            },
        )

    async def resolve_trust(self, domain: str) -> Dict[str, Any]:
        """Return the resolved trust breakdown for ``domain``."""
        return await self.client.request("GET", f"{self._P}/trust/{domain}")

    # -- Dashboard / graph / routing --------------------------------------
    async def dashboard(self) -> Dict[str, Any]:
        """Return aggregate trust-dashboard statistics."""
        return await self.client.request("GET", f"{self._P}/dashboard")

    async def network_graph(self) -> Dict[str, Any]:
        """Return the full known federation network graph (nodes + edges)."""
        return await self.client.request("GET", f"{self._P}/graph")

    async def list_routes(
        self,
        dest: Optional[str] = None,
        include_withdrawn: bool = False,
    ) -> Dict[str, Any]:
        """List the routing information base (RIB) of path-vector routes."""
        params: Dict[str, Any] = {"include_withdrawn": include_withdrawn}
        if dest is not None:
            params["dest"] = dest
        return await self.client.request("GET", f"{self._P}/routes", params=params)

    async def exchange_routes(self) -> Dict[str, Any]:
        """Trigger an immediate route-advertisement exchange with all peers."""
        return await self.client.request("POST", f"{self._P}/routes/exchange")

    async def network_health(self) -> Dict[str, Any]:
        """Return aggregate routing/reachability/resilience statistics."""
        return await self.client.request("GET", f"{self._P}/network-health")

    # -- Cross-domain value transfer, reserves & swaps --------------------
    async def get_value_settings(self) -> Dict[str, Any]:
        """Return cross-domain value-transfer settings."""
        return await self.client.request("GET", f"{self._P}/value/settings")

    async def update_value_settings(
        self,
        transfer_max_per_tx: Optional[str] = None,
        reserve_max: Optional[str] = None,
        swap_default_spread: Optional[str] = None,
        transfer_min_trust: Optional[str] = None,
        supported_currencies: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Update cross-domain value-transfer settings (decimal strings)."""
        body: Dict[str, Any] = {}
        if transfer_max_per_tx is not None:
            body["transfer_max_per_tx"] = transfer_max_per_tx
        if reserve_max is not None:
            body["reserve_max"] = reserve_max
        if swap_default_spread is not None:
            body["swap_default_spread"] = swap_default_spread
        if transfer_min_trust is not None:
            body["transfer_min_trust"] = transfer_min_trust
        if supported_currencies is not None:
            body["supported_currencies"] = supported_currencies
        return await self.client.request("PUT", f"{self._P}/value/settings", json=body)

    async def list_reserves(self) -> Dict[str, Any]:
        """List per-peer, per-currency reserve balances."""
        return await self.client.request("GET", f"{self._P}/value/reserves")

    async def list_swap_rates(self) -> Dict[str, Any]:
        """List configured cross-currency swap rates."""
        return await self.client.request("GET", f"{self._P}/value/swap-rates")

    async def upsert_swap_rate(
        self,
        from_currency: str,
        to_currency: str,
        rate: str,
        spread: Optional[str] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        """Create or update a swap rate.

        Args:
            from_currency: Source currency code.
            to_currency: Target currency code.
            rate: Conversion rate as a decimal string.
            spread: Optional spread as a decimal string.
            enabled: Whether the rate is active.
        """
        return await self.client.request(
            "PUT",
            f"{self._P}/value/swap-rates",
            json={
                "from_currency": from_currency,
                "to_currency": to_currency,
                "rate": rate,
                "spread": spread,
                "enabled": enabled,
            },
        )

    async def list_transfers(
        self,
        direction: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """List cross-domain value transfers."""
        params: Dict[str, Any] = {"limit": limit}
        if direction is not None:
            params["direction"] = direction
        if status is not None:
            params["status"] = status
        return await self.client.request(
            "GET", f"{self._P}/value/transfers", params=params
        )

    async def reconcile_reserves(self) -> Dict[str, Any]:
        """Return a reserve-vs-escrow reconciliation report."""
        return await self.client.request("GET", f"{self._P}/value/reconcile")

    # -- Network messaging resource limits --------------------------------
    async def get_messaging_settings(self) -> Dict[str, Any]:
        """Return network-messaging resource-limit settings."""
        return await self.client.request("GET", f"{self._P}/messaging/settings")

    async def update_messaging_settings(
        self,
        rate_window_seconds: Optional[str] = None,
        rate_max_per_window: Optional[str] = None,
        coalesce_window_seconds: Optional[str] = None,
        shed_trust_threshold: Optional[str] = None,
        shed_priority_max: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update network-messaging resource-limit settings (decimal strings)."""
        body: Dict[str, Any] = {}
        if rate_window_seconds is not None:
            body["rate_window_seconds"] = rate_window_seconds
        if rate_max_per_window is not None:
            body["rate_max_per_window"] = rate_max_per_window
        if coalesce_window_seconds is not None:
            body["coalesce_window_seconds"] = coalesce_window_seconds
        if shed_trust_threshold is not None:
            body["shed_trust_threshold"] = shed_trust_threshold
        if shed_priority_max is not None:
            body["shed_priority_max"] = shed_priority_max
        return await self.client.request(
            "PUT", f"{self._P}/messaging/settings", json=body
        )

    # -- Federated-search resource limits ---------------------------------
    async def get_search_settings(self) -> Dict[str, Any]:
        """Return federated-search resource-limit settings."""
        return await self.client.request("GET", f"{self._P}/search/settings")

    async def update_search_settings(
        self,
        fanout_timeout_seconds: Optional[str] = None,
        max_results_per_peer: Optional[str] = None,
        max_cached_results: Optional[str] = None,
        rate_max_per_window: Optional[str] = None,
        rate_window_seconds: Optional[str] = None,
        min_trust: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update federated-search resource-limit settings (decimal strings)."""
        body: Dict[str, Any] = {}
        if fanout_timeout_seconds is not None:
            body["fanout_timeout_seconds"] = fanout_timeout_seconds
        if max_results_per_peer is not None:
            body["max_results_per_peer"] = max_results_per_peer
        if max_cached_results is not None:
            body["max_cached_results"] = max_cached_results
        if rate_max_per_window is not None:
            body["rate_max_per_window"] = rate_max_per_window
        if rate_window_seconds is not None:
            body["rate_window_seconds"] = rate_window_seconds
        if min_trust is not None:
            body["min_trust"] = min_trust
        return await self.client.request("PUT", f"{self._P}/search/settings", json=body)


# =============================================================================
# Account monetization & revenue sharing
# =============================================================================
class MonetizationAPI:
    """Account monetization & revenue sharing (POST_TYPES feature 16).

    Admin endpoints manage which accounts are monetized, payout cycles, and
    analytics; self-service endpoints let a caller inspect their own
    monetization status and engagement-score breakdown.
    """

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    # -- Admin surface ----------------------------------------------------
    async def set_user_monetization(
        self, user_id: int, is_monetized: bool, reason: Optional[str] = None
    ) -> Dict[str, Any]:
        """Enable or disable monetization for a user (admin).

        Requires MonetizationAdmin permission.
        """
        body: Dict[str, Any] = {"is_monetized": is_monetized}
        if reason is not None:
            body["reason"] = reason
        return await self.client.request(
            "PUT", f"/admin/users/{user_id}/monetization", json=body
        )

    async def list_accounts(self, status: str = "monetized") -> Dict[str, Any]:
        """List monetization accounts.

        Args:
            status: ``monetized`` | ``unmonetized`` | ``all``.
        """
        return await self.client.request(
            "GET", "/admin/monetization/accounts", params={"status": status}
        )

    async def list_payouts(self, hours: int = 720) -> Dict[str, Any]:
        """List payout history over the last ``hours`` (1..8760)."""
        return await self.client.request(
            "GET", "/admin/monetization/payouts", params={"hours": hours}
        )

    async def analytics(self) -> Dict[str, Any]:
        """Return monetization analytics (admin)."""
        return await self.client.request("GET", "/admin/monetization/analytics")

    async def list_events(self, limit: int = 100) -> Dict[str, Any]:
        """List recent monetization events (admin; limit 1..500)."""
        return await self.client.request(
            "GET", "/admin/monetization/events", params={"limit": limit}
        )

    async def set_default_monetized(self, default_monetized: bool) -> Dict[str, Any]:
        """Set whether new accounts are monetized by default (admin)."""
        return await self.client.request(
            "PUT",
            "/admin/settings/monetization/default",
            json={"default_monetized": default_monetized},
        )

    async def trigger_payout(self, cycle_hours: Optional[int] = None) -> Dict[str, Any]:
        """Run a payout cycle immediately (admin).

        Args:
            cycle_hours: Optional cycle window in hours (1..8760).
        """
        body: Dict[str, Any] = {}
        if cycle_hours is not None:
            body["cycle_hours"] = cycle_hours
        return await self.client.request(
            "POST", "/admin/monetization/payout/trigger", json=body or None
        )

    # -- Self-service surface ---------------------------------------------
    async def my_status(self) -> Dict[str, Any]:
        """Return the caller's own monetization status + recent payouts."""
        return await self.client.request("GET", "/social/monetization/me")

    async def my_score(self) -> Dict[str, Any]:
        """Return the caller's engagement-score breakdown."""
        return await self.client.request("GET", "/social/monetization/me/score")


# =============================================================================
# Admin: Mail-in-a-Box provisioning & mailbox administration
# =============================================================================
class AdminMailAPI:
    """Mail administration (mounted at ``/admin/mail``).

    Wraps the Mail-in-a-Box status/provisioning surface: domains, managed
    domains, per-domain pricing, mailbox accounts (create / bulk / suspend /
    resume / delete / transfer), aliases, and MiaB reconciliation. All
    endpoints require the appropriate mail-admin permissions.
    """

    _P = "/admin/mail"

    def __init__(self, client: TxwtfClient):
        self.client: TxwtfClient = client

    def _auth_headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.client.token:
            headers["Authorization"] = f"Bearer {self.client.token}"
        return headers

    # -- Status / domains -------------------------------------------------
    async def status(self) -> Dict[str, Any]:
        """Return Mail-in-a-Box connectivity/status info."""
        return await self.client.request("GET", f"{self._P}/status")

    async def list_domains(self) -> Dict[str, Any]:
        """List domains known to Mail-in-a-Box."""
        return await self.client.request("GET", f"{self._P}/domains")

    async def domain_stats(self) -> Dict[str, Any]:
        """Return per-domain account + alias counts from the local DB."""
        return await self.client.request("GET", f"{self._P}/domain-stats")

    async def import_domains(self) -> Dict[str, Any]:
        """Import the MiaB domain list into the managed-domains config."""
        return await self.client.request("POST", f"{self._P}/domains/import")

    async def get_managed_domains(self) -> Dict[str, Any]:
        """Return the admin-curated managed-domains list + default domain."""
        return await self.client.request("GET", f"{self._P}/managed-domains")

    async def set_managed_domains(self, domains: List[str]) -> Dict[str, Any]:
        """Replace the admin-curated managed-domains list.

        Pass an empty list to clear (re-enabling lazy MiaB import).
        """
        return await self.client.request(
            "PUT", f"{self._P}/managed-domains", json={"domains": domains}
        )

    # -- Per-domain pricing -----------------------------------------------
    async def list_pricing(self) -> Dict[str, Any]:
        """Return the pricing tier for every managed domain + default."""
        return await self.client.request("GET", f"{self._P}/pricing")

    async def set_pricing(
        self,
        domain: str,
        mailbox_daily_scrip: Optional[str] = None,
        mailbox_enabled: Optional[bool] = None,
        alias_create_scrip: Optional[str] = None,
        storage_scrip_per_gb: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Set or clear pricing fields for ``domain`` (or ``default``).

        For each decimal-string field: a non-empty value sets it, an empty
        string ``""`` clears the override (falls back to the platform default),
        and ``None`` (omitted) leaves it unchanged.
        """
        body: Dict[str, Any] = {}
        if mailbox_daily_scrip is not None:
            body["mailbox_daily_scrip"] = mailbox_daily_scrip
        if mailbox_enabled is not None:
            body["mailbox_enabled"] = mailbox_enabled
        if alias_create_scrip is not None:
            body["alias_create_scrip"] = alias_create_scrip
        if storage_scrip_per_gb is not None:
            body["storage_scrip_per_gb"] = storage_scrip_per_gb
        return await self.client.request(
            "PUT", f"{self._P}/pricing/{domain}", json=body
        )

    # -- Accounts ---------------------------------------------------------
    async def list_accounts(
        self,
        domain: Optional[str] = None,
        owner_user_id: Optional[int] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List mailbox accounts, optionally filtered."""
        params: Dict[str, Any] = {}
        if domain is not None:
            params["domain"] = domain
        if owner_user_id is not None:
            params["owner_user_id"] = owner_user_id
        if status is not None:
            params["status"] = status
        return await self.client.request(
            "GET", f"{self._P}/accounts", params=params or None
        )

    async def create_account(
        self,
        email: str,
        owner_user_id: int,
        password: Optional[str] = None,
        quota_mb: Optional[int] = None,
        address_type: str = "additional",
        privileges: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Provision a new mailbox account.

        Args:
            email: The mailbox address.
            owner_user_id: The txwtf user who owns the mailbox.
            password: MiaB password (auto-generated + returned once if omitted).
            quota_mb: Optional mailbox quota in MB.
            address_type: ``primary`` | ``additional`` | ``shared`` | ``system``.
            privileges: Optional MiaB privileges (e.g. ``["admin"]``).

        Returns:
            ``{"account": {...}, "generated_password": str|None}``.
        """
        body: Dict[str, Any] = {
            "email": email,
            "owner_user_id": owner_user_id,
            "address_type": address_type,
        }
        if password is not None:
            body["password"] = password
        if quota_mb is not None:
            body["quota_mb"] = quota_mb
        if privileges is not None:
            body["privileges"] = privileges
        return await self.client.request("POST", f"{self._P}/accounts", json=body)

    async def bulk_create_accounts(
        self, csv_content: bytes, filename: str = "accounts.csv"
    ) -> Dict[str, Any]:
        """Bulk-provision mailboxes from a CSV upload.

        Args:
            csv_content: CSV bytes with columns
                ``email,owner_user_id[,quota_mb,address_type,password]``.
            filename: Opaque upload filename.
        """
        files = {"file": (filename, csv_content, "text/csv")}
        response = await self.client.client.post(
            f"{self._P}/accounts/bulk",
            headers=self._auth_headers(),
            files=files,
        )
        response.raise_for_status()
        return response.json()

    async def suspend_account(self, account_id: int) -> Dict[str, Any]:
        """Suspend a mailbox account."""
        return await self.client.request(
            "POST", f"{self._P}/accounts/{account_id}/suspend"
        )

    async def resume_account(self, account_id: int) -> Dict[str, Any]:
        """Resume a suspended mailbox account."""
        return await self.client.request(
            "POST", f"{self._P}/accounts/{account_id}/resume"
        )

    async def delete_account(self, account_id: int) -> Dict[str, Any]:
        """Delete a mailbox account (removes it from MiaB)."""
        return await self.client.request("DELETE", f"{self._P}/accounts/{account_id}")

    async def transfer_account(
        self, account_id: int, new_owner_user_id: int
    ) -> Dict[str, Any]:
        """Reassign ownership of a mailbox to a different txwtf user."""
        return await self.client.request(
            "POST",
            f"{self._P}/accounts/{account_id}/transfer",
            json={"new_owner_user_id": new_owner_user_id},
        )

    # -- Aliases ----------------------------------------------------------
    async def list_aliases(self) -> Dict[str, Any]:
        """List mail aliases."""
        return await self.client.request("GET", f"{self._P}/aliases")

    async def create_alias(
        self,
        address: str,
        forwards_to: List[str],
        permitted_senders: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Create a mail alias.

        Args:
            address: The alias address.
            forwards_to: Target addresses the alias forwards to.
            permitted_senders: Optional allowlist of permitted senders.
        """
        body: Dict[str, Any] = {
            "address": address,
            "forwards_to": forwards_to,
        }
        if permitted_senders is not None:
            body["permitted_senders"] = permitted_senders
        return await self.client.request("POST", f"{self._P}/aliases", json=body)

    async def delete_alias(self, alias_id: int) -> Dict[str, Any]:
        """Delete a mail alias by its local id."""
        return await self.client.request("DELETE", f"{self._P}/aliases/{alias_id}")

    # -- Reconciliation ---------------------------------------------------
    async def sync(self) -> Dict[str, Any]:
        """Reconcile the local mailbox DB against Mail-in-a-Box."""
        return await self.client.request("POST", f"{self._P}/sync")
