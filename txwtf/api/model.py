from datetime import datetime, timedelta
from decimal import Decimal
import re
from typing import Optional, Union, List, Dict, Any

from pydantic import EmailStr, field_validator

from sqlmodel import SQLModel, Field

from txwtf.core.model import User
from txwtf.core.codes import PermissionCode
from txwtf.core.social import sanitize_html_field


class ResponseSchema(SQLModel):
    message: Optional[str] = None
    code: Optional[int] = 1  # ErrorCode.NoError
    data: Optional[dict] = None


class UrlResponseSchema(SQLModel):
    url: str


class InfoSchema(ResponseSchema):
    version: str
    start_time: datetime


class Registration(SQLModel):
    username: str
    password: str
    verify_password: str
    name: str
    email: EmailStr
    add_user_to_default_group: Optional[bool] = True
    invite_code: Optional[str] = None
    # Whether to auto-provision a Mail-in-a-Box mailbox for the new
    # user at ``<username>@<default_domain>``. Defaults to ``False``
    # so creating an account never silently provisions a mailbox
    # without explicit user consent.
    auto_create_mailbox: Optional[bool] = False

    class Config:
        json_schema_extra = {
            "example": {
                "username": "user",
                "email": "user@example.com",
                "password": "passWord1234@",
                "verify_password": "passWord1234@",
                "name": "Mr User",
                "add_user_to_default_group": "true",
                "invite_code": "abc123xyz",
                "auto_create_mailbox": False,
            }
        }


class Login(SQLModel):
    username: str
    password: str
    expire_delta: Optional[timedelta] = timedelta(seconds=3600)
    # The session token of a guest this client was signed in as
    # (txwtf.core.guests). With guests.offer_merge_on_signin on, the response
    # then carries guest_merge, and POST /guest/merge moves the guest over.
    guest_token: Optional[str] = Field(default=None, max_length=4096)

    class Config:
        json_schema_extra = {
            "example": {
                "username": "user",
                "password": "passWord1234@",
                "expire_delta": 3600,
            }
        }


class LoginResponse(SQLModel):
    user: User
    expires: datetime
    token: str
    session_uuid: str
    force_password_change: bool = False
    # Present when the login sent a live guest's guest_token and merging is
    # offered: {guest: {id, username, name}, conversations, blocks}.
    guest_merge: Optional[Dict[str, Any]] = None


class LoginChallengeResponse(SQLModel):
    """Returned by POST /user/login instead of a token when the account has
    the emailed second factor turned on (#16). No user object, no token."""

    two_factor_required: bool = True
    method: str = "email"
    challenge: str
    expires_in: int

    class Config:
        json_schema_extra = {
            "example": {
                "two_factor_required": True,
                "method": "email",
                "challenge": "Q9mUj4Z1x0bR7nVt2LcYw8sDp3HkGfA5",
                "expires_in": 300,
            }
        }


class OIDCLoginReq(SQLModel):
    """Optional body of POST /user/login/oidc. The credential itself is the
    OIDC access token in the Authorization header, not a body field."""

    # Same meaning as Login.expire_delta; capped at the refresh-token lifetime
    # (30 days) so a session cannot outlive the grant it was minted from.
    expire_delta: Optional[timedelta] = timedelta(seconds=3600)
    # As Login.guest_token.
    guest_token: Optional[str] = Field(default=None, max_length=4096)

    class Config:
        json_schema_extra = {"example": {"expire_delta": 3600}}


class LoginTwoFactorReq(SQLModel):
    """Second step of a two-factor login: the challenge handle from the
    password step plus the 6-digit code that was emailed."""

    challenge: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=16)
    # As Login.guest_token.
    guest_token: Optional[str] = Field(default=None, max_length=4096)

    class Config:
        json_schema_extra = {
            "example": {
                "challenge": "Q9mUj4Z1x0bR7nVt2LcYw8sDp3HkGfA5",
                "code": "123456",
            }
        }


class GroupCreate(SQLModel):
    group_name: str
    description: Optional[str] = None
    permissions: List[PermissionCode] = []
    add_creator_to_group: bool = False


class AddGroupPermissionReq(SQLModel):
    group_id: int
    permission_codes: List[PermissionCode]


class CurrencyDescReq(SQLModel):
    currency_symbol: str
    currency_desc: str


class CurrencyCreateReq(SQLModel):
    symbol: str = Field(
        max_length=32,
        description="Currency symbol (uppercase letters and numbers only, max 32 chars)",
    )
    description: str = ""
    max_issuance: Decimal = Field(
        gt=Decimal("0"), description="Max issuance must be greater than zero"
    )
    decimal_precision: int = Field(
        default=8, ge=0, le=18, description="Number of decimal places to display (0-18)"
    )

    @field_validator("symbol")
    @classmethod
    def validate_symbol(cls, v: str) -> str:
        if not v:
            raise ValueError("Currency symbol cannot be empty")
        if len(v) > 32:
            raise ValueError("Currency symbol cannot be longer than 32 characters")
        if not re.match(r"^[A-Z0-9]+$", v):
            raise ValueError(
                "Currency symbol must be uppercase letters and numbers only (no spaces or special characters)"
            )
        return v


class CurrencyDecimalPrecisionReq(SQLModel):
    currency_symbol: str
    decimal_precision: int = Field(
        ge=0, le=18, description="Number of decimal places to display (0-18)"
    )


class CurrencyMaxIssuanceReq(SQLModel):
    currency_symbol: str
    max_issuance: Decimal


class GroupAssociationReq(SQLModel):
    group_id: int = Field(default=1, foreign_key="group.id")
    user_id: int = Field(default=1, foreign_key="user.id")
    is_group_admin: bool = Field(default=False)


class SetGroupAdminReq(SQLModel):
    group_id: int = Field(foreign_key="group.id")
    user_id: int = Field(foreign_key="user.id")
    is_group_admin: bool


class SetUserAdminReq(SQLModel):
    """Request body for setting a user's system admin status."""

    user_id: int = Field(foreign_key="user.id")
    is_admin: bool


class SetUserPasswordReq(SQLModel):
    """Request body for admin to set a user's password."""

    user_id: int = Field(foreign_key="user.id")
    new_password: str = Field(min_length=1)
    force_change_on_login: bool = Field(default=False)


class ChangeOwnPasswordReq(SQLModel):
    """Request body for a user to change their own password."""

    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8)


class PasswordResetRequestReq(SQLModel):
    """Request body to start a forgot-password flow by email."""

    email: EmailStr


class PasswordResetConfirmReq(SQLModel):
    """Request body to complete a forgot-password flow with a code."""

    email: EmailStr
    code: str = Field(min_length=1, max_length=32)
    new_password: str = Field(min_length=1)


class UserUpdateReq(SQLModel):
    """Request body for updating a user's profile."""

    user_id: int
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    password: Optional[str] = None
    avatar_url: Optional[str] = None  # Legacy: use avatar_file_id instead
    avatar_file_id: Optional[int] = None  # UserFile ID for avatar
    header_image_url: Optional[str] = None
    header_image_file_id: Optional[int] = None  # UserFile ID for header image
    header_text: Optional[str] = None
    card_image_url: Optional[str] = None
    card_image_file_id: Optional[int] = None  # UserFile ID for card image
    profile_bg_url: Optional[str] = None
    profile_bg_file_id: Optional[int] = (
        None  # UserFile ID for profile screen background
    )
    description: Optional[str] = None
    enabled: Optional[bool] = None
    timezone: Optional[str] = None  # IANA timezone identifier
    timezone_source: Optional[str] = None  # "geoip" or "browser"
    storage_limit: Optional[int] = None  # User's storage limit in bytes (admin only)
    notification_email_enabled: Optional[bool] = (
        None  # Enable/disable notification emails
    )
    # Require an emailed code at login (#16). Owner-only to enable (verified
    # email required); owner or admin to disable.
    login_2fa_email_enabled: Optional[bool] = None


class BankAccountTransferReq(SQLModel):
    from_account_id: (
        int  # TODO: consider allowing string for name and auto converting to ID
    )
    to_account_id: int
    amount: Decimal = Field(
        gt=Decimal("0"), description="Amount must be greater than zero"
    )
    currency_symbol: str


class BankAccountsAllowNegativeReq(SQLModel):
    account_name: str
    currency_symbol: str
    allow: bool
    limit: Optional[Decimal] = Field(
        default=Decimal("0"), ge=Decimal("0"), description="Limit must be non-negative"
    )


class GroupDescSetReq(SQLModel):
    group_name: str
    description: str


class MarketLimitOrderReq(SQLModel):
    account_id: int
    currency_symbol: str
    exchange_currency_symbol: str
    amount: Decimal = Field(
        gt=Decimal("0"), description="Amount must be greater than zero"
    )
    exchange_amount: Decimal = Field(
        gt=Decimal("0"), description="Exchange amount must be greater than zero"
    )

    class Config:
        json_schema_extra = {
            "example": {
                "account_id": 1,
                "currency_symbol": "USD",
                "exchange_currency_symbol": "BTC",
                "amount": "4000.00",
                "exchange_amount": "2.00",
            }
        }


class MarketCancelLimitOrderReq(SQLModel):
    order_id: int

    class Config:
        json_schema_extra = {"example": {"order_id": 1}}


class MarketMarketOrderReq(SQLModel):
    """Request model for placing a market order.

    A market order executes immediately at the best available price.
    - side: 'buy' to buy base currency, 'sell' to sell base currency
    - base_symbol: The currency being bought/sold (e.g., 'BTC')
    - quote_symbol: The currency used to price/pay (e.g., 'USD')
    - amount: Amount in base currency (for sells) or quote currency (for buys)
    """

    account_id: int
    side: str = Field(description="Order side: 'buy' or 'sell'")
    base_symbol: str = Field(description="Base currency symbol (e.g., 'BTC')")
    quote_symbol: str = Field(description="Quote currency symbol (e.g., 'USD')")
    amount: Decimal = Field(gt=Decimal("0"), description="Amount to trade")
    slippage_percent: Optional[Decimal] = Field(
        default=Decimal("1.0"),
        ge=Decimal("0"),
        le=Decimal("100"),
        description="Maximum acceptable slippage percentage (default 1%)",
    )

    class Config:
        json_schema_extra = {
            "example": {
                "account_id": 1,
                "side": "buy",
                "base_symbol": "BTC",
                "quote_symbol": "USD",
                "amount": "1000.00",
                "slippage_percent": "1.0",
            }
        }


class SystemLogEntry(SQLModel):
    """Schema for system log entries returned from the API."""

    id: int
    user_id: Optional[int] = None
    username: Optional[str] = None
    auth_user_id: Optional[int] = None
    event_code: int
    event_time: Optional[datetime] = None
    event_desc: Optional[str] = None
    referrer: Optional[str] = None
    user_agent: Optional[str] = None
    remote_addr: Optional[str] = None
    endpoint: Optional[str] = None


class SystemLogResponse(SQLModel):
    """Response schema for paginated system log entries."""

    entries: List[SystemLogEntry]
    total_count: int
    limit: int
    offset: int


class UserListEntry(SQLModel):
    """Schema for user list entries returned from the API."""

    id: int
    username: str
    email: str
    name: str
    avatar_url: Optional[str] = None
    avatar_file_id: Optional[int] = None
    card_image_url: Optional[str] = None
    email_verified: Optional[bool] = False
    enabled: bool = True
    created_time: Optional[datetime] = None
    last_login: Optional[datetime] = None
    last_activity: Optional[datetime] = None
    status: Optional[str] = "offline"
    is_admin: Optional[bool] = False
    last_login_country: Optional[str] = None
    post_count: Optional[int] = 0
    view_count: Optional[int] = 0
    engagement_score: Optional[str] = "0"
    is_monetized: Optional[bool] = False


class UserListResponse(SQLModel):
    """Response schema for paginated user list."""

    users: List[UserListEntry]
    total_count: int
    limit: int
    offset: int


class GroupMembershipInfo(SQLModel):
    """Schema for group membership info with admin status."""

    group_id: int
    group_name: str
    is_group_admin: bool = False


class UserEmblemInfo(SQLModel):
    """Schema for user emblem/badge info."""

    emblem_type: str
    name: str
    icon: Optional[str] = "fa-star"
    color: Optional[str] = None


class UserProfileResponse(SQLModel):
    """Response schema for detailed user profile."""

    id: int
    username: str
    email: str
    name: str
    avatar_url: Optional[str] = None
    avatar_file_id: Optional[int] = None
    header_image_url: Optional[str] = None
    header_image_file_id: Optional[int] = None
    header_text: Optional[str] = None
    card_image_url: Optional[str] = None
    card_image_file_id: Optional[int] = None
    profile_bg_url: Optional[str] = None
    profile_bg_file_id: Optional[int] = None
    email_verified: Optional[bool] = False
    notification_email_enabled: Optional[bool] = True
    login_2fa_email_enabled: Optional[bool] = False
    description: Optional[str] = None
    enabled: bool = True
    created_time: Optional[datetime] = None
    last_login: Optional[datetime] = None
    last_login_country: Optional[str] = None
    timezone: Optional[str] = None  # IANA timezone identifier
    timezone_source: Optional[str] = "geoip"  # "geoip" or "browser"
    view_count: Optional[int] = 0
    post_count: Optional[int] = 0
    status: Optional[str] = "offline"
    is_admin: Optional[bool] = False
    # A guest account (txwtf.core.guests), signed in with a device key.
    is_guest: bool = False
    storage_limit: Optional[int] = None  # User's storage limit in bytes
    emblems: List[UserEmblemInfo] = []  # List of user emblems/badges
    groups: List[GroupMembershipInfo] = (
        []
    )  # List of group memberships with admin status

    @field_validator("description")
    @classmethod
    def _sanitize_description(cls, v: Optional[str]) -> Optional[str]:
        # Defense in depth: the description is sanitized when written
        # (core.update_user), but rows stored before that existed may still
        # hold raw HTML. The SPA injects this field with innerHTML, so never
        # let unsanitized markup leave the API.
        return sanitize_html_field(v)


# =========================================================================
# Loan API Models
# =========================================================================


class LoanOfferCreateReq(SQLModel):
    """Request body for creating a loan offer."""

    currency_symbol: str = Field(description="Currency to lend")
    principal_amount: Decimal = Field(gt=Decimal("0"), description="Amount to lend")
    interest_rate: Decimal = Field(
        ge=Decimal("0"), description="Annual interest rate as decimal (0.05 = 5%)"
    )
    term_days: int = Field(gt=0, description="Loan duration in days")
    interest_type: int = Field(default=1, description="1=SIMPLE, 2=COMPOUND")
    compound_period_days: int = Field(
        default=30, ge=1, description="For compound interest, days between compounding"
    )
    min_collateral_amount: Decimal = Field(
        default=Decimal("0"),
        ge=Decimal("0"),
        description="Minimum collateral amount in collateral currency units",
    )
    collateral_currency_symbol: Optional[str] = Field(
        default=None, description="Required currency for collateral"
    )
    description: str = Field(
        default="", max_length=1024, description="Optional offer description"
    )
    expires_at: Optional[datetime] = Field(
        default=None, description="When the offer expires"
    )

    class Config:
        json_schema_extra = {
            "example": {
                "currency_symbol": "USD",
                "principal_amount": "10000.00",
                "interest_rate": "0.05",
                "term_days": 365,
                "interest_type": 1,
                "min_collateral_amount": "1.5",
                "collateral_currency_symbol": "BTC",
                "description": "1-year loan at 5% APR",
            }
        }


class LoanOfferCancelReq(SQLModel):
    """Request body for cancelling a loan offer."""

    offer_id: int


class LoanAcceptOfferReq(SQLModel):
    """Request body for accepting a loan offer."""

    offer_id: int
    collateral_amount: Optional[Decimal] = Field(
        default=None, ge=Decimal("0"), description="Amount of collateral to provide"
    )

    class Config:
        json_schema_extra = {"example": {"offer_id": 1, "collateral_amount": "2.5"}}


class LoanPaymentReq(SQLModel):
    """Request body for making a loan payment."""

    loan_id: int
    amount: Decimal = Field(gt=Decimal("0"), description="Payment amount")

    class Config:
        json_schema_extra = {"example": {"loan_id": 1, "amount": "500.00"}}


class LoanForgiveReq(SQLModel):
    """Request body for forgiving a loan."""

    loan_id: int


class LoanOfferResponse(SQLModel):
    """Response schema for a loan offer."""

    id: int
    lender_user_id: int
    lender_username: str
    currency_symbol: str
    principal_amount: str
    interest_rate: str
    term_days: int
    interest_type: str
    compound_period_days: int
    min_collateral_amount: str
    collateral_currency_symbol: str
    description: str
    status: str
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None


class LoanResponse(SQLModel):
    """Response schema for a loan."""

    id: int
    offer_id: Optional[int] = None
    borrower_user_id: int
    lender_user_id: int
    currency_symbol: str
    principal_amount: str
    interest_rate: str
    term_days: int
    interest_type: str
    total_interest: str
    total_due: str
    amount_paid: str
    remaining: str
    collateral_currency_symbol: str
    collateral_amount: str
    status: str
    forgiven: bool
    funded_at: Optional[datetime] = None
    due_at: Optional[datetime] = None
    paid_off_at: Optional[datetime] = None
    last_payment_at: Optional[datetime] = None


class LoanPaymentResponse(SQLModel):
    """Response schema for a loan payment."""

    id: int
    loan_id: int
    amount: str
    principal_portion: str
    interest_portion: str
    paid_at: Optional[datetime] = None


class LoanSummaryResponse(SQLModel):
    """Response schema for detailed loan summary."""

    loan_id: int
    status: str
    currency: str
    principal: str
    interest_rate: str
    interest_type: str
    term_days: int
    total_interest: str
    total_due: str
    amount_paid: str
    principal_paid: str
    interest_paid: str
    remaining: str
    collateral_currency: str
    collateral_amount: str
    funded_at: Optional[str] = None
    due_at: Optional[str] = None
    paid_off_at: Optional[str] = None
    last_payment_at: Optional[str] = None
    payments: List[LoanPaymentResponse] = []
    borrower_user_id: int
    lender_user_id: int


# ====================
# Statistics Schemas
# ====================


class VolumeByPair(SQLModel):
    """Volume breakdown by trading pair."""

    from_currency_id: int
    to_currency_id: int
    trade_count: int
    from_volume: float
    to_volume: float


class TimeSeriesPoint(SQLModel):
    """A single point in a time series."""

    time: str
    count: int


class LoginTimeSeriesPoint(SQLModel):
    """A single point in login time series."""

    time: str
    logins: int


class ExchangeStatsResponse(SQLModel):
    """Response schema for exchange statistics."""

    total_trades: int
    total_volume: float
    volume_by_pair: List[VolumeByPair] = []
    trades_over_time: List[TimeSeriesPoint] = []
    period_hours: int
    computed_at: str


class VolumeByCurrency(SQLModel):
    """Volume breakdown by currency."""

    currency_id: int
    transfer_count: int
    volume: float


class TransferStatsResponse(SQLModel):
    """Response schema for transfer statistics."""

    total_transfers: int
    total_volume: float
    volume_by_currency: List[VolumeByCurrency] = []
    transfers_over_time: List[TimeSeriesPoint] = []
    period_hours: int
    computed_at: str


class RequestsByEndpoint(SQLModel):
    """Request count by endpoint."""

    endpoint: Optional[str] = None
    count: int
    avg_time_ms: float


class RequestsByStatus(SQLModel):
    """Request count by status code."""

    status_code: int
    count: int


class ApiStatsResponse(SQLModel):
    """Response schema for API statistics."""

    total_requests: int
    avg_response_time_ms: float
    requests_by_endpoint: List[RequestsByEndpoint] = []
    requests_by_status: List[RequestsByStatus] = []
    unique_hosts: int
    requests_over_time: List[TimeSeriesPoint] = []
    period_hours: int
    computed_at: str


class UserStatsResponse(SQLModel):
    """Response schema for user statistics."""

    total_users: int
    new_users: int
    active_sessions: int
    logins: int
    logouts: int
    activity_over_time: List[LoginTimeSeriesPoint] = []
    period_hours: int
    computed_at: str


class UserDetailStatsResponse(SQLModel):
    """Response schema for detailed user statistics."""

    user_id: int
    login_count: int
    last_login: Optional[str] = None
    session_count: int
    trade_count: int
    transfer_count: int
    period_hours: int
    computed_at: str


#
# Traffic analytics (docs/roadmap/TRAFFIC_ANALYTICS.md, TA3)
#


class TrafficLiveResponse(SQLModel):
    """The last complete minute, summed across nodes."""

    start: str
    end: str
    window_seconds: int
    requests: int
    requests_per_second: float
    requests_by_status_class: Dict[str, int] = {}
    latency_ms_avg: Optional[float] = None
    latency_ms_max: Optional[float] = None
    latency_ms_p50: Optional[float] = None
    latency_ms_p95: Optional[float] = None
    latency_ms_p99: Optional[float] = None
    bytes_in_per_second: float
    bytes_out_per_second: float
    logins: Dict[str, int] = {}
    refusals: Dict[str, int] = {}
    ws_sessions: Dict[str, int] = {}
    clients: Dict[str, int] = {}
    connections_live: float
    connections_live_by_node: Dict[str, float] = {}
    sessions_active: Optional[float] = None


class TrafficSeriesPoint(SQLModel):
    """One bucket of a series. ``value`` is what the series measures (see
    ``kind``); count, sum, min and max are the raw aggregates, absent for a
    per-node gauge."""

    t: str
    labels: Dict[str, str] = {}
    value: Optional[float] = None
    count: Optional[int] = None
    sum: Optional[float] = None
    min: Optional[float] = None
    max: Optional[float] = None
    p50: Optional[float] = None
    p95: Optional[float] = None
    p99: Optional[float] = None
    hist: Optional[List[int]] = None


class TrafficSeriesResponse(SQLModel):
    name: str
    kind: str
    step: str
    start: str
    end: str
    points: List[TrafficSeriesPoint] = []


class TrafficTopEntry(SQLModel):
    value: str
    count: int
    share: float


class TrafficTopResponse(SQLModel):
    by: str
    hours: int
    start: str
    end: str
    total: int
    entries: List[TrafficTopEntry] = []


#
# Data Retention Models
#


class RetentionSettingResponse(SQLModel):
    """Response schema for a single retention setting."""

    data_type: str
    days: int
    enabled: bool


class RetentionSettingsResponse(SQLModel):
    """Response schema for all retention settings."""

    settings: Dict[str, RetentionSettingResponse] = {}


class RetentionStatsDataType(SQLModel):
    """Statistics for a single data type's retention."""

    total_records: int
    records_to_purge: int
    retention_days: int
    cutoff_date: str
    oldest_record: Optional[str] = None


class RetentionStatsResponse(SQLModel):
    """Response schema for retention statistics."""

    stats: Dict[str, RetentionStatsDataType] = {}


class PurgeResultDataType(SQLModel):
    """Result of purging a single data type."""

    data_type: str
    enabled: bool = True
    dry_run: bool = False
    records_deleted: int = 0
    records_to_delete: int = 0
    retention_days: int = 0
    cutoff_date: Optional[str] = None
    message: Optional[str] = None
    error: Optional[str] = None


class PurgeAllResponse(SQLModel):
    """Response schema for purging all data types."""

    dry_run: bool = False
    results: Dict[str, PurgeResultDataType] = {}


class RetentionSettingSetRequest(SQLModel):
    """Request schema for setting a retention policy."""

    data_type: str
    days: Optional[int] = None
    enabled: Optional[bool] = None


class RetentionJobStatusResponse(SQLModel):
    """Response schema for retention job status."""

    running: bool
    enabled: bool
    interval_hours: int
    last_run: Optional[str] = None
    next_run: Optional[str] = None


class RetentionJobConfigRequest(SQLModel):
    """Request schema for configuring the retention job."""

    enabled: Optional[bool] = None
    interval_hours: Optional[int] = None


class StatsJobStatusResponse(SQLModel):
    """Response schema for stats job status."""

    running: bool
    enabled: bool
    interval_seconds: int
    hours_list: List[int] = []
    last_run: Optional[str] = None
    next_run: Optional[str] = None
    last_duration_seconds: Optional[float] = None
    last_error: Optional[str] = None


class StatsJobConfigRequest(SQLModel):
    """Request schema for configuring the stats job."""

    enabled: Optional[bool] = None
    interval_seconds: Optional[int] = None
    hours_list: Optional[List[int]] = None


class ExportDataRequest(SQLModel):
    """Request schema for exporting data."""

    data_type: str
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    format: str = "json"
    limit: int = 10000


#
# Stream API models
#


class StreamCreateRequest(SQLModel):
    """Request schema for creating a stream."""

    name: str = Field(max_length=100, description="Stream display name")
    slug: Optional[str] = Field(
        default=None,
        max_length=100,
        description="URL-safe identifier (auto-generated if not provided)",
    )
    description: Optional[str] = Field(default=None, max_length=500)
    visibility: str = Field(
        default="private",
        description="Stream visibility: private, group, public, anonymous",
    )
    owner_group_id: Optional[int] = Field(
        default=None, description="Optional group that co-owns stream"
    )
    max_subscribers: Optional[int] = Field(
        default=None, description="Max subscriber count (null = unlimited)"
    )
    message_retention_hours: Optional[int] = Field(
        default=24, description="Hours to retain messages (null = forever)"
    )
    allow_anonymous_read: bool = Field(
        default=False,
        description="Allow reading without auth (for anonymous visibility)",
    )


class StreamUpdateRequest(SQLModel):
    """Request schema for updating a stream."""

    name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    visibility: Optional[str] = Field(default=None)
    max_subscribers: Optional[int] = None
    message_retention_hours: Optional[int] = None
    allow_anonymous_read: Optional[bool] = None
    enabled: Optional[bool] = None


class StreamResponse(SQLModel):
    """Response schema for a stream."""

    id: int
    name: str
    slug: str
    description: Optional[str]
    owner_id: int
    owner_group_id: Optional[int]
    visibility: str
    max_subscribers: Optional[int]
    message_retention_hours: Optional[int]
    allow_anonymous_read: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime
    subscriber_count: Optional[int] = None
    is_owner: Optional[bool] = None
    is_subscribed: Optional[bool] = None

    @field_validator("description")
    @classmethod
    def _sanitize_description(cls, v: Optional[str]) -> Optional[str]:
        # See UserProfileResponse: sanitized on write too, this covers legacy rows.
        return sanitize_html_field(v)


class StreamInviteRequest(SQLModel):
    """Request schema for inviting a user to a stream."""

    user_id: int = Field(description="User ID to invite")
    grant_read: bool = Field(default=True, description="Grant read permission")
    grant_write: bool = Field(default=False, description="Grant write permission")
    grant_invite: bool = Field(default=False, description="Grant invite permission")
    message: Optional[str] = Field(
        default=None, max_length=500, description="Optional invitation message"
    )
    expires_hours: Optional[int] = Field(
        default=168, description="Hours until invitation expires (null = never)"
    )


class StreamInvitationResponse(SQLModel):
    """Response schema for a stream invitation."""

    id: int
    stream_id: int
    stream_name: str
    stream_slug: str
    inviter_id: int
    invitee_id: int
    grant_read: bool
    grant_write: bool
    grant_invite: bool
    message: Optional[str]
    status: str
    expires_at: Optional[datetime]
    created_at: datetime
    responded_at: Optional[datetime]


class StreamSubscriberResponse(SQLModel):
    """Response schema for a stream subscriber."""

    id: int
    stream_id: int
    user_id: int
    can_read: bool
    can_write: bool
    can_invite: bool
    can_manage: bool
    invited_by_id: Optional[int]
    invited_at: datetime
    accepted: bool
    accepted_at: Optional[datetime]


class SubscriberPermissionsRequest(SQLModel):
    """Request schema for updating subscriber permissions."""

    can_read: Optional[bool] = None
    can_write: Optional[bool] = None
    can_invite: Optional[bool] = None
    can_manage: Optional[bool] = None


# =============================================================
# Wallet API Models
# =============================================================


class DepositAddressResponse(SQLModel):
    """Response schema for a provisioned deposit address."""

    currency_symbol: str
    address: str
    created_at: Optional[datetime] = None
    active: bool = True


class DepositHistoryEntry(SQLModel):
    """A single external deposit record."""

    id: int
    currency_symbol: str
    deposit_address_id: int
    address: Optional[str] = None
    tx_hash: str
    vout_index: int
    amount: Decimal
    status: str
    confirmations: int
    required_confirmations: int
    detected_at: Optional[datetime] = None
    confirmed_at: Optional[datetime] = None
    credited_at: Optional[datetime] = None


class DepositHistoryResponse(SQLModel):
    """Response schema for paginated deposit history."""

    deposits: List[DepositHistoryEntry]
    total: int


class WithdrawalRequest(SQLModel):
    """Request schema for initiating a withdrawal."""

    account_id: int
    currency_symbol: str
    to_address: str
    amount: Decimal
    user_fee_rate: Optional[Decimal] = None


class Withdrawal2FARequest(SQLModel):
    """Request schema for submitting withdrawal 2FA code."""

    code: str


class WithdrawalResponse(SQLModel):
    """Serialized external withdrawal record."""

    id: int
    user_id: int
    account_id: int
    currency_symbol: str
    to_address: str
    amount: Decimal
    network_fee: Decimal
    total_deducted: Decimal
    status: str
    auto_approved: bool
    requires_2fa: bool
    twofa_verified: bool
    tx_hash: Optional[str] = None
    confirmations: int = 0
    created_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    broadcast_at: Optional[datetime] = None
    confirmed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    error_message: Optional[str] = None


class WithdrawalHistoryResponse(SQLModel):
    """Response schema for paginated withdrawal history."""

    withdrawals: List[WithdrawalResponse]
    total: int


class FeeEstimateResponse(SQLModel):
    """Response schema for a withdrawal fee estimate."""

    currency_symbol: str
    fee: Decimal


class WalletSettingsResponse(SQLModel):
    """Per-currency wallet settings for a user."""

    user_id: int
    currency_symbol: str
    auto_approve_threshold: Decimal
    require_2fa_for_withdrawals: bool
    email_on_deposit_detected: bool
    email_on_deposit_confirmed: bool
    email_on_withdrawal_approved: bool
    email_on_withdrawal_confirmed: bool
    default_withdrawal_address: Optional[str] = None
    system_auto_approve_threshold: Decimal


class WalletSettingsRequest(SQLModel):
    """Request schema for updating wallet settings."""

    auto_approve_threshold: Optional[Decimal] = None
    require_2fa_for_withdrawals: Optional[bool] = None
    email_on_deposit_detected: Optional[bool] = None
    email_on_deposit_confirmed: Optional[bool] = None
    email_on_withdrawal_approved: Optional[bool] = None
    email_on_withdrawal_confirmed: Optional[bool] = None
    default_withdrawal_address: Optional[str] = None


class WalletStatusResponse(SQLModel):
    """Admin-facing wallet daemon status."""

    currency_symbol: str
    enabled: bool
    hot_wallet_loaded: bool
    wallet_name: Optional[str] = None
    balance: Optional[str] = None
    txcount: Optional[str] = None
    warnings: Optional[str] = None
    error: Optional[str] = None
    # What the coin node supports (see txwtf.core.wallet.capabilities), so
    # the admin UI can disable operations the node does not offer.
    capabilities: Optional[Dict[str, Any]] = None


class WalletConfigResponse(SQLModel):
    """Serialized wallet configuration."""

    currency_symbol: str
    rpc_host: str
    rpc_port: int
    rpc_user: str
    wallet_name: Optional[str] = None
    required_confirmations: int
    default_fee_rate: Decimal
    min_fee_rate: Decimal
    max_fee_rate: Decimal
    min_deposit: Decimal
    min_withdrawal: Decimal
    max_withdrawal: Decimal
    system_auto_approve_threshold: Decimal
    verification_required_for_withdrawals: bool
    enabled: bool
    hot_wallet_loaded: bool


class WalletConfigRequest(SQLModel):
    """Request schema for updating wallet configuration."""

    rpc_host: Optional[str] = None
    rpc_port: Optional[int] = None
    rpc_user: Optional[str] = None
    rpc_password: Optional[str] = None
    wallet_name: Optional[str] = None
    required_confirmations: Optional[int] = None
    default_fee_rate: Optional[Decimal] = None
    min_fee_rate: Optional[Decimal] = None
    max_fee_rate: Optional[Decimal] = None
    min_deposit: Optional[Decimal] = None
    min_withdrawal: Optional[Decimal] = None
    max_withdrawal: Optional[Decimal] = None
    system_auto_approve_threshold: Optional[Decimal] = None
    verification_required_for_withdrawals: Optional[bool] = None
    enabled: Optional[bool] = None


class WalletJobQueueStats(SQLModel):
    """Runtime metrics for the wallet job queue."""

    running: bool
    shards: int
    workers_per_shard: int
    metrics: Dict[str, int]
    pending: Dict[str, int]


class WalletJobStatusResponse(SQLModel):
    """Status payload for the wallet background job manager."""

    job_name: str
    instance_id: str
    state: str
    enabled: bool
    interval_seconds: int
    initial_delay_seconds: int
    shutdown_timeout_seconds: float
    last_run: Optional[str] = None
    next_run: Optional[str] = None
    last_duration_seconds: Optional[float] = None
    last_error: Optional[str] = None
    current_execution_id: Optional[str] = None
    total_executions: int
    total_failures: int
    consecutive_failures: int
    last_result: Optional[Dict[str, Any]] = None
    queue: WalletJobQueueStats


class WalletReserveResponse(SQLModel):
    """Admin-facing wallet reserve coverage payload."""

    currency_symbol: str
    wallet_enabled: bool
    hot_wallet_loaded: bool
    hot_wallet_balance: Decimal
    bank_balance: Decimal
    liabilities: Decimal
    reserve_ratio: Optional[Decimal] = None
    reserve_percent: Optional[Decimal] = None
    deficit: Decimal
    max_issuance: Decimal
    allow_issuance: bool
    notes: Optional[List[str]] = None


class StreamPublishRequest(SQLModel):
    """Request schema for publishing a message to a stream."""

    message: str = Field(max_length=10000, description="Message content")
    message_type: str = Field(
        default="text", description="Type of message: text, json, etc."
    )
    extra: Optional[Dict] = Field(default=None, description="Optional message metadata")


# =========================================================================
# Notification API Models
# =========================================================================


class NotificationResponse(SQLModel):
    """Response schema for a notification."""

    id: int
    user_id: int
    notification_type: str
    message: str
    viewed: bool
    related_id: Optional[int] = None
    related_type: Optional[str] = None
    extra_data: Optional[Dict] = None
    created_at: Optional[datetime] = None
    viewed_at: Optional[datetime] = None
    # True when this notification points at a post/conversation that has since
    # been deleted or expired (resolved from tombstone records). ``gone_reason``
    # carries a PostGoneReason value (or "conversation_deleted") for display.
    stale: bool = False
    gone_reason: Optional[str] = None


class NotificationListResponse(SQLModel):
    """Response schema for a list of notifications."""

    notifications: List[NotificationResponse]
    total_count: int
    unviewed_count: int
    limit: int
    offset: int


class NotificationMarkViewedRequest(SQLModel):
    """Request schema for marking notifications as viewed."""

    notification_ids: Optional[List[int]] = Field(
        default=None,
        description="List of notification IDs to mark as viewed. If empty/null, marks all as viewed.",
    )


class NotificationCountResponse(SQLModel):
    """Response schema for notification count."""

    unviewed_count: int


class BackgroundSettingsResponse(SQLModel):
    """Response schema for all background settings."""

    mode: str = Field(description="Background mode: 'webgl', 'attachment', or 'theme'")
    webgl_type: Optional[str] = Field(
        default=None, description="WebGL background type (e.g., 'earth')"
    )
    attachment_id: Optional[int] = Field(
        default=None, description="UserFile ID for attachment background"
    )
    attachment_fit: Optional[str] = Field(
        default=None,
        description="Attachment fit mode: 'fill', 'cover', 'contain', or 'tile'",
    )
    attachment_url: Optional[str] = Field(
        default=None,
        description="Resolved URL for the attachment (if attachment_id is set)",
    )
    video_ids: Optional[List[int]] = Field(
        default=None,
        description="UserFile IDs for the videos background (a random one is "
        "chosen per page load)",
    )
    videos_fit: Optional[str] = Field(
        default=None,
        description="Videos fit mode: 'fill', 'cover', 'contain', or 'tile'",
    )
    videos_cycle: Optional[bool] = Field(
        default=None,
        description="If True, cycle through the videos pool in-session (advance "
        "on end); if False (default), pick one random video per page load",
    )


class UserStatusUpdateRequest(SQLModel):
    """Request schema for setting user manual status."""

    status: Optional[str] = Field(
        default=None,
        description="Manual status to set: 'busy', 'dnd', 'invisible', or null to clear",
    )


class UserStatusResponse(SQLModel):
    """Response schema for user status."""

    user_id: int
    username: str
    status: str = Field(description="Public-facing status (what others see)")
    manual_status: Optional[str] = Field(
        default=None, description="User-set status override (only visible to self)"
    )
    last_activity: Optional[datetime] = None
    in_call: Optional[bool] = Field(
        default=None,
        description=(
            "Whether the user is in a call: shown to the user and, under their "
            "in_call setting 'mutuals', to their mutual follows; null otherwise"
        ),
    )


# ==================== Email Settings ====================


class EmailSettingsResponse(SQLModel):
    """Response schema for email server settings."""

    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_from_address: str = ""
    smtp_from_name: str = "tx.wtf"
    smtp_configured: bool = False
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_use_ssl: bool = True
    imap_configured: bool = False


class EmailSettingsUpdateRequest(SQLModel):
    """Request schema for updating email server settings."""

    email_enabled: Optional[bool] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_use_tls: Optional[bool] = None
    smtp_use_ssl: Optional[bool] = None
    smtp_from_address: Optional[str] = None
    smtp_from_name: Optional[str] = None
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    imap_username: Optional[str] = None
    imap_password: Optional[str] = None
    imap_use_ssl: Optional[bool] = None


class EmailTestResponse(SQLModel):
    """Response schema for email connection test."""

    success: bool
    message: str


class EmailTestSendRequest(SQLModel):
    """Request schema for sending a test email."""

    to_address: str


class EmailVerificationRequest(SQLModel):
    """Request schema for verifying an email code."""

    code: str


class EmailVerificationResponse(SQLModel):
    """Response schema for email verification."""

    success: bool
    message: str


class EmailVerificationSendResponse(SQLModel):
    """Response schema for sending verification email."""

    success: bool
    message: str


# ==================== Notification Email Job ====================


class NotificationEmailJobStatusResponse(SQLModel):
    """Response schema for notification email job status."""

    running: bool
    enabled: bool
    interval_minutes: int
    last_run: Optional[str] = None
    next_run: Optional[str] = None
    last_emails_sent: Optional[int] = None
    last_error: Optional[str] = None


class NotificationEmailJobConfigRequest(SQLModel):
    """Request schema for configuring the notification email job."""

    enabled: Optional[bool] = None
    interval_minutes: Optional[int] = None


# ==================== Invite Codes ====================


class InviteCodeResponse(SQLModel):
    """Response schema for an invite code."""

    id: int
    code: str
    creator_user_id: int
    max_uses: Optional[int] = None
    use_count: int
    is_active: bool
    created_at: str
    expires_at: Optional[str] = None
    note: Optional[str] = None


class InviteCodeListResponse(SQLModel):
    """Response schema for paginated invite code list."""

    codes: List[InviteCodeResponse]
    total_count: int
    limit: int
    offset: int


class InviteCodeCreateRequest(SQLModel):
    """Request schema for creating an invite code."""

    max_uses: Optional[int] = None
    expires_at: Optional[str] = None
    note: Optional[str] = None


class InviteCodeUseResponse(SQLModel):
    """Response schema for an invite code use record."""

    id: int
    user_id: int
    username: str
    name: str
    avatar_url: Optional[str] = None
    used_at: str


class InviteCodeUsesResponse(SQLModel):
    """Response schema for paginated invite code uses."""

    uses: List[InviteCodeUseResponse]
    total_count: int
    limit: int
    offset: int


class InviteCodeStatsResponse(SQLModel):
    """Response schema for user invite code statistics."""

    total_codes: int
    active_codes: int
    inactive_codes: int
    total_registrations: int


class InviteCodeValidateResponse(SQLModel):
    """Response schema for invite code validation."""

    valid: bool
    error: Optional[str] = None


class InviteOnlyModeResponse(SQLModel):
    """Response schema for invite-only mode status."""

    invite_only: bool


class InviteOnlyModeRequest(SQLModel):
    """Request schema for setting invite-only mode."""

    invite_only: bool
