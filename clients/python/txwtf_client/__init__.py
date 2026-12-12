"""Python client for the txwtf API.

    from txwtf_client import TxwtfClient

    async with TxwtfClient("https://tx.wtf") as client:
        await client.login(username, password)
        me = await client.user.get_self()

Only httpx is required. ``pip install 'txwtf-client[ws]'`` adds the
websockets package for :class:`WebSocketClient` (``client.ws``).
"""

from txwtf_client.client import (
    DEFAULT_TIMEOUT,
    HAS_WEBSOCKETS,
    AdminBillingAPI,
    AdminFederationAPI,
    AdminMailAPI,
    AuthAPI,
    BankAPI,
    BillingAPI,
    CallsAPI,
    E2EEAPI,
    EmailAPI,
    GroupAPI,
    GuestAPI,
    InfoSchema,
    InviteAPI,
    LoanAPI,
    LogsAPI,
    MarketAPI,
    MediaStoreAPI,
    MemoryAPI,
    MonetizationAPI,
    NotificationAPI,
    PermsAPI,
    RegistryAPI,
    RetentionAPI,
    SearchAPI,
    SiteAPI,
    SocialAPI,
    StatsAPI,
    TrafficAPI,
    StreamAPI,
    SystemLogEntry,
    SystemLogResponse,
    TwoFactorRequired,
    TxwtfClient,
    UserAPI,
    WebSocketClient,
)

__version__ = "0.7.2"

__all__ = [
    "DEFAULT_TIMEOUT",
    "HAS_WEBSOCKETS",
    "AdminBillingAPI",
    "AdminFederationAPI",
    "AdminMailAPI",
    "AuthAPI",
    "BankAPI",
    "BillingAPI",
    "CallsAPI",
    "E2EEAPI",
    "EmailAPI",
    "GroupAPI",
    "GuestAPI",
    "InfoSchema",
    "InviteAPI",
    "LoanAPI",
    "LogsAPI",
    "MarketAPI",
    "MediaStoreAPI",
    "MemoryAPI",
    "MonetizationAPI",
    "NotificationAPI",
    "PermsAPI",
    "RegistryAPI",
    "RetentionAPI",
    "SearchAPI",
    "SiteAPI",
    "SocialAPI",
    "StatsAPI",
    "TrafficAPI",
    "StreamAPI",
    "SystemLogEntry",
    "SystemLogResponse",
    "TwoFactorRequired",
    "TxwtfClient",
    "UserAPI",
    "WebSocketClient",
    "__version__",
]
