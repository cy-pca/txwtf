from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from enum import Enum as PyEnum
import uuid

# from pydantic import BaseModel, Field, EmailStr
from pydantic import EmailStr

from sqlmodel import SQLModel, Column, Field
from sqlalchemy.dialects import mysql as mysql_types
from sqlalchemy import text as sa_text
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    DECIMAL,
    Integer,
    String,
    Text,
    TypeDecorator,
    false,
    func,
    Index,
    UniqueConstraint,
)


class EventCode(TypeDecorator):
    """An INTEGER column that always binds as a plain ``int``.

    Event codes are ``IntEnum`` members, and ``table=True`` models skip
    pydantic validation, so a member reaches the driver unconverted. PyMySQL
    escapes unknown types with ``str()``, and on Python < 3.11 ``str()`` of an
    ``IntEnum`` is its *name* -- ``"SystemLogEventCode.StatsJobCompleted"``,
    not ``"16"``. MySQL then coerces that non-numeric string to 0, so writes
    silently store 0 and comparisons silently match nothing. Python 3.11
    changed ``__str__`` back to the numeric form, which is why this depends on
    the interpreter version and not just the database.

    Coercing here fixes both directions -- insert values and WHERE-clause
    comparisons -- for every caller, instead of relying on each call site to
    remember an ``int()`` cast.
    """

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else int(value)


class StreamVisibility(str, PyEnum):
    """Stream visibility options."""

    PRIVATE = "private"  # Only invited users can subscribe
    GROUP = "group"  # Only group members can subscribe
    PUBLIC = "public"  # Anyone can subscribe (still requires auth)
    ANONYMOUS = "anonymous"  # Anyone can subscribe without auth


class StreamInvitationStatus(str, PyEnum):
    """Status of stream invitation."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"


class NotificationType(str, PyEnum):
    """Types of user notifications."""

    TRANSFER_SENT = "transfer_sent"
    TRANSFER_RECEIVED = "transfer_received"
    ORDER_SUBMITTED = "order_submitted"
    ORDER_CANCELLED = "order_cancelled"
    ORDER_FILLED = "order_filled"
    ORDER_COMPLETE = "order_complete"
    LOAN_OFFER_SUBMITTED = "loan_offer_submitted"
    LOAN_OFFER_ACCEPTED = "loan_offer_accepted"
    LOAN_OFFER_CANCELLED = "loan_offer_cancelled"
    LOAN_REQUEST_SUBMITTED = "loan_request_submitted"
    LOAN_REQUEST_ACCEPTED = "loan_request_accepted"
    # Social notifications
    POST_LIKED = "post_liked"
    POST_REPLIED = "post_replied"
    POST_REPOSTED = "post_reposted"
    POST_MENTIONED = "post_mentioned"
    POST_TIPPED = "post_tipped"
    POST_UNLOCKED = "post_unlocked"
    POST_PROMOTED = "post_promoted"
    USER_FOLLOWED = "user_followed"
    # Direct message notifications
    DIRECT_MESSAGE = "direct_message"
    DM_UNLOCKED = "dm_unlocked"
    DM_REACTION = "dm_reaction"
    GROUP_INVITE = "group_invite"
    GROUP_REMOVED = "group_removed"
    GROUP_ROLE_CHANGED = "group_role_changed"
    # Account monetization notifications (POST_TYPES feature 16)
    ACCOUNT_MONETIZED = "account_monetized"
    ACCOUNT_DEMONETIZED = "account_demonetized"
    MONETIZATION_PAYOUT = "monetization_payout"
    # Wallet notifications
    DEPOSIT_DETECTED = "deposit_detected"
    DEPOSIT_CONFIRMED = "deposit_confirmed"
    DEPOSIT_CREDITED = "deposit_credited"
    WITHDRAWAL_PENDING = "withdrawal_pending"
    WITHDRAWAL_APPROVED = "withdrawal_approved"
    WITHDRAWAL_BROADCAST = "withdrawal_broadcast"
    WITHDRAWAL_CONFIRMED = "withdrawal_confirmed"
    EMAIL_VERIFICATION_SENT = "email_verification_sent"
    # Scrip / billing notifications (Item 7)
    SCRIP_LOW_BALANCE = "scrip_low_balance"
    SCRIP_TOPUP_CREDITED = "scrip_topup_credited"
    SCRIP_CONTRACT_LAPSED = "scrip_contract_lapsed"
    SCRIP_CONTRACT_SUSPENDED = "scrip_contract_suspended"
    SCRIP_CONTRACT_RESUMED = "scrip_contract_resumed"
    # Mailbox lifecycle notifications
    MAILBOX_PROVISIONED = "mailbox_provisioned"
    MAILBOX_DELETED = "mailbox_deleted"
    MAILBOX_SUSPENDED = "mailbox_suspended"
    MAILBOX_RESUMED = "mailbox_resumed"
    MAILBOX_PASSWORD_ROTATED = "mailbox_password_rotated"
    MAILBOX_RESET = "mailbox_reset"
    MAILBOX_EXPORTED = "mailbox_exported"
    MAILBOX_RESTORED = "mailbox_restored"
    MAILBOX_USERNAME_GENERATED = "mailbox_username_generated"
    MAILBOX_TRANSFERRED = "mailbox_transferred"
    # Mailbox marketplace notifications
    MAILBOX_LISTED = "mailbox_listed"
    MAILBOX_LISTING_CANCELLED = "mailbox_listing_cancelled"
    MAILBOX_BID_PLACED = "mailbox_bid_placed"
    MAILBOX_BID_CANCELLED = "mailbox_bid_cancelled"
    MAILBOX_SOLD = "mailbox_sold"
    MAILBOX_PURCHASED = "mailbox_purchased"
    # New mail arrival notification (set by background poller)
    MAILBOX_MESSAGE_RECEIVED = "mailbox_message_received"
    # Federation network messaging (Phase 10) — inbound cross-domain activity
    # that targets a local user (mention, reply, reaction, follow, DM, or a
    # value transfer received from a peer domain).
    FEDERATED_MENTION = "federated_mention"
    FEDERATED_REPLY = "federated_reply"
    FEDERATED_REACTION = "federated_reaction"
    FEDERATED_FOLLOW = "federated_follow"
    FEDERATED_DIRECT_MESSAGE = "federated_direct_message"
    FEDERATED_TRANSFER_RECEIVED = "federated_transfer_received"
    FEDERATED_ACTIVITY = "federated_activity"
    # Encrypted media shared with a local user by a remote owner (M4).
    FEDERATED_MEDIA_GRANT = "federated_media_grant"


class UserStatus(str, PyEnum):
    """User online status options."""

    ONLINE = "online"
    OFFLINE = "offline"
    AWAY = "away"
    BUSY = "busy"
    DND = "dnd"  # Do Not Disturb
    INVISIBLE = "invisible"  # Appears offline to others but is actually online


class EmblemType(str, PyEnum):
    """Types of user emblems/badges."""

    VERIFIED = "verified"
    VIP = "vip"
    FOUNDER = "founder"
    CONTRIBUTOR = "contributor"
    MODERATOR = "moderator"
    CUSTOM = "custom"
    DM_RECEIVED = "dm_received"
    MONETIZED = "monetized"


class PostVisibility(str, PyEnum):
    """Post visibility options."""

    PUBLIC = "public"  # Visible to everyone
    FOLLOWERS = "followers"  # Visible to followers only
    GROUP = "group"  # Visible to specific group(s)
    PRIVATE = "private"  # Direct message / private post
    UNLISTED = "unlisted"  # Not shown in public feeds but accessible via link


class PostGoneReason(str, PyEnum):
    """Reason a post is no longer available (POST_TYPES feature)."""

    DELETED_BY_AUTHOR = "deleted_by_author"
    DELETED_BY_ADMIN = "deleted_by_admin"
    EXPIRED = "expired"
    NOT_FOUND = "not_found"


class PromotionTier(str, PyEnum):
    """Paid promotion tiers (POST_TYPES feature)."""

    BASIC = "basic"
    STANDARD = "standard"
    PREMIUM = "premium"


class StorageBackendType(str, PyEnum):
    """Supported attachment storage backend types."""

    FILESYSTEM = "filesystem"  # Local filesystem storage
    HTTP = "http"  # External HTTP/HTTPS URLs (read-only reference)
    S3 = "s3"  # Amazon S3 or S3-compatible (SeaweedFS, etc.)
    SFTP = "sftp"  # SFTP/SSH-based storage


class SystemObject(SQLModel):
    id: Optional[int] = Field(default=None, primary_key=True)
    metadata_id: Optional[int] = Field(default=None, foreign_key="objectmetadata.id")


class ObjectMetadata(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    uuid: Optional[str] = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_type=String(48),
        max_length=48,
        unique=True,
        index=True,
    )
    desc: Optional[str] = Field(default=None, sa_type=String(1024), max_length=1024)
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )
    accessed_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    created_by: Optional[int] = Field(default=None, foreign_key="user.id")


# TODO: add invite links for registration
class User(SystemObject, table=True):
    username: str = Field(index=True, unique=True, sa_type=String(256), max_length=256)
    email: EmailStr = Field(unique=True, sa_type=String(256), max_length=256)
    password: str = Field(sa_type=String(1024), max_length=1024)
    name: str = Field(sa_type=String(1024), max_length=1024)
    # Avatar can be a URL (legacy) or reference a UserFile
    avatar_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    avatar_file_id: Optional[int] = Field(
        default=None, foreign_key="userfile.id", index=True
    )
    header_image_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    header_image_file_id: Optional[int] = Field(
        default=None, foreign_key="userfile.id", index=True
    )
    header_text: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    card_image_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    card_image_file_id: Optional[int] = Field(
        default=None, foreign_key="userfile.id", index=True
    )
    # Profile screen background
    profile_bg_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    profile_bg_file_id: Optional[int] = Field(
        default=None, foreign_key="userfile.id", index=True
    )
    alternate_email: Optional[EmailStr] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    email_verified: Optional[bool] = False
    alternate_email_verified: Optional[bool] = False
    email_verification_code: Optional[str] = Field(
        default=None, sa_type=String(32), max_length=32
    )
    email_verification_code_expires: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Wrong guesses against the pending email_verification_code. The code is
    # burned once this reaches core.EMAIL_VERIFY_MAX_ATTEMPTS, and a new code
    # starts the count again.
    email_verification_attempts: int = Field(
        default=0,
        sa_column=Column(Integer(), nullable=False, server_default="0"),
    )
    last_notification_email_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    notification_email_enabled: Optional[bool] = True
    # Opt-in second factor at login: when set (and the email is verified) a
    # correct password yields an emailed 6-digit code challenge instead of a
    # token. Only the account owner may turn it on; see core.update_user.
    login_2fa_email_enabled: bool = Field(
        default=False,
        sa_column=Column(Boolean(), nullable=False, server_default=false()),
    )
    # Use TEXT (off-row) so the User table fits within MySQL's 65535-byte
    # in-row size limit; the previous VARCHAR(10240) (utf8mb4 -> ~40KB inline)
    # plus the other wide VARCHARs pushed CREATE TABLE over the limit.
    description: Optional[str] = Field(default=None, sa_type=Text, max_length=10240)
    # TODO: remove these in favor of object metadata table
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )
    accessed_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    # is_admin: Optional[bool] = False  # TODO: remove- redunant with group perms
    # TODO: move last login tracking to a table
    last_login: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    last_login_addr: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    last_login_country: Optional[str] = Field(
        default=None, sa_type=String(2), max_length=2
    )
    timezone: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64
    )  # IANA timezone identifier (e.g., "America/New_York")
    timezone_source: Optional[str] = Field(
        default="geoip", sa_type=String(16), max_length=16
    )  # "geoip" or "browser" - where to get timezone from
    view_count: Optional[int] = 0
    post_view_count: Optional[int] = 0
    post_count: Optional[int] = 0
    enabled: bool = True

    # Federated identity (docs/roadmap/FEDERATED_AUTH.md).
    #
    # ``subject_uuid`` is an opaque, stable, never-reassigned identifier used as
    # the OIDC ``sub`` under the ``uuid``/``federated`` subject formats. It is
    # assigned lazily (see txwtf.core.oidc_subject.user_subject) so no backfill
    # is needed to switch formats later.
    subject_uuid: Optional[str] = Field(
        default=None, sa_type=String(48), max_length=48, unique=True, index=True
    )
    # NULL for a local account. For a *shadow* account -- a local row standing in
    # for a person whose credentials live on a peer instance -- this is that
    # peer's domain. Shadow accounts have no usable password and can only be
    # authenticated by their home instance, never by a local password check.
    home_domain: Optional[str] = Field(
        default=None, sa_type=String(253), max_length=253, index=True
    )

    # Guest accounts (docs/roadmap/CALLS_AND_GUESTS.md, C1a). A guest is a row
    # made for whoever proves it holds an Ed25519 device key, or for a sublevels
    # hub's client, with no usable password. ``guest_key`` is that device key
    # (base64url) or ``hub:<client id>``; it is never serialized, since the
    # salted guest id exists so that the key says nothing to another instance.
    # ``guest_seen`` is the last sign-in, for the idle-removal job.
    is_guest: bool = Field(
        default=False,
        sa_column=Column(Boolean(), nullable=False, server_default=false(), index=True),
    )
    guest_key: Optional[str] = Field(
        default=None,
        sa_type=String(160),
        max_length=160,
        unique=True,
        index=True,
        exclude=True,
    )
    guest_seen: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    invited_by: Optional[int] = None  # Legacy field (user_id who invited)
    invited_by_code_id: Optional[int] = Field(
        default=None,
        foreign_key="invitecode.id",
        index=True,
        description="Invite code used during registration",
    )
    status: Optional[str] = Field(default="offline", sa_type=String(32), max_length=32)
    manual_status: Optional[str] = Field(
        default=None, sa_type=String(32), max_length=32
    )  # User-set status (BUSY, DND, INVISIBLE)
    last_activity: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )  # Last API activity timestamp
    is_admin: Optional[bool] = False
    force_password_change: Optional[bool] = (
        False  # Force user to change password on next login
    )
    storage_limit: Optional[int] = Field(
        default=2 * 1024 * 1024 * 1024,  # 2GB default
        description="User's storage limit in bytes",
        sa_column=Column(BigInteger()),
    )

    # Account monetization & revenue sharing (POST_TYPES feature)
    is_monetized: bool = Field(default=False, index=True)
    monetized_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    demonetized_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    monetization_set_by: Optional[int] = Field(
        default=None, foreign_key="user.id"
    )  # Admin user_id who set the status (null = self)
    engagement_score: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    engagement_score_updated_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    # Content filter threshold: hide posts with (like_count - dislike_count)
    # below this value. Default -3 is lenient (only hides heavily disliked).
    read_level: int = Field(default=-3)


class Group(SystemObject, table=True):
    name: str = Field(index=True, unique=True, sa_type=String(256), max_length=256)
    desc: Optional[str] = Field(sa_type=String(1024), max_length=1024)
    creator_user_id: int = Field(default=1, foreign_key="user.id")


class GroupAssociation(SystemObject, table=True):
    group_id: int = Field(default=1, foreign_key="group.id")
    user_id: int = Field(default=1, foreign_key="user.id")
    is_group_admin: bool = Field(default=False)

    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uix_group_association"),
    )


class InviteCode(SystemObject, table=True):
    """Invite codes for user registration."""

    code: str = Field(index=True, unique=True, sa_type=String(64), max_length=64)
    creator_user_id: int = Field(foreign_key="user.id", index=True)
    max_uses: Optional[int] = Field(
        default=None, description="Maximum number of uses (None = unlimited)"
    )
    use_count: int = Field(default=0)
    is_active: bool = Field(default=True, index=True)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True)),
    )
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    note: Optional[str] = Field(
        default=None,
        sa_type=String(256),
        max_length=256,
        description="Optional note about this invite code",
    )


class InviteCodeUse(SystemObject, table=True):
    """Tracks each use of an invite code."""

    invite_code_id: int = Field(foreign_key="invitecode.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    used_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True)),
    )

    __table_args__ = (
        UniqueConstraint("invite_code_id", "user_id", name="uix_invite_code_use"),
    )


class GlobalSettings(SystemObject, table=True):
    var: str = Field(sa_type=String(256), max_length=256)
    val: Optional[str] = Field(sa_type=Text())
    # TODO: to save space, add different columns for different data types
    parent_id: Optional[int] = None
    user_id: Optional[int] = Field(
        default=None, foreign_key="user.id"
    )  # track user that created this setting

    # TODO: remove these and use metadata
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )
    accessed_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )

    __table_args__ = (
        UniqueConstraint("var", "parent_id", name="uix_settings_var_parent"),
    )


class UserPreference(SystemObject, table=True):
    """Per-user preferences/settings that override system defaults."""

    user_id: int = Field(foreign_key="user.id", index=True)
    key: str = Field(sa_type=String(256), max_length=256)
    value: Optional[str] = Field(sa_type=String(512), max_length=512)
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )

    __table_args__ = (UniqueConstraint("user_id", "key", name="uix_user_preference"),)


# A settings path: 768 characters (MySQL's limit for a utf8mb4 key), compared
# byte for byte everywhere (MySQL's default collation ignores case and accents).
_PATH = String(768).with_variant(
    mysql_types.VARCHAR(768, collation="utf8mb4_bin"), "mysql", "mariadb"
)


class StateNode(SQLModel, table=True):
    """One setting on TX.WTF's state tree, keyed by its dotted path.

    docs/roadmap/LIBCVC_INTEGRATION.md section 3 (LC2): this table replaces
    ``GlobalSettings`` and ``UserPreference``, which stay read-only for a
    release. The table is the truth; ``txwtf.core.settings`` loads it into an
    in-memory tree and writes through to it.

    - ``value`` is the value's text in the form ``type`` names
      (``txwtf.core.settings_schema.encode``); NULL is a node with no value.
    - ``secret`` rows are never loaded into the tree, only read through the
      settings service.
    - ``rev`` goes up by one on every write, so a worker can tell a change it
      has seen from one it missed.
    """

    __tablename__ = "state_node"

    path: str = Field(sa_type=_PATH, max_length=768, primary_key=True)
    value: Optional[str] = Field(default=None, sa_type=Text())
    type: str = Field(default="str", sa_type=String(16), max_length=16)
    secret: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    owner_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    rev: int = Field(
        default=0,
        sa_column=Column(BigInteger, nullable=False, server_default=sa_text("0")),
    )
    modified_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    modified_by: Optional[int] = Field(default=None)


class StateAcl(SQLModel, table=True):
    """Who may read and write the settings under a path prefix (LC2).

    The row whose prefix covers a path at a segment boundary, longest first,
    decides; with none, nobody may. ``read_code`` (which also governs has and
    list) and ``write_code`` are ``|``-separated tokens, any of which allows a
    caller: a ``PermissionCode`` name, ``*`` (anyone) or ``@owner`` (the user a
    ``users.<id>`` path belongs to). Empty is nobody: the service's own setting.
    ``txwtf.core.settings_schema.acl_allows`` is the rule, and
    ``default_acl`` the first rows.
    """

    __tablename__ = "state_acl"

    prefix: str = Field(sa_type=_PATH, max_length=768, primary_key=True)
    read_code: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    write_code: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)


class UserEmblem(SystemObject, table=True):
    """Emblem/badge assigned to a user."""

    user_id: int = Field(foreign_key="user.id", index=True)
    emblem_type: str = Field(sa_type=String(64), max_length=64, default="custom")
    name: str = Field(sa_type=String(128), max_length=128)
    icon: Optional[str] = Field(default="fa-star", sa_type=String(64), max_length=64)
    color: Optional[str] = Field(default=None, sa_type=String(64), max_length=64)
    granted_by: Optional[int] = Field(default=None, foreign_key="user.id")
    granted_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    __table_args__ = (
        UniqueConstraint("user_id", "emblem_type", "name", name="uix_user_emblem"),
    )


class ClientTracking(SystemObject):
    referrer: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    user_agent: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    remote_addr: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    endpoint: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)
    # Geolocation fields
    geo_country_code: Optional[str] = Field(
        default=None, sa_type=String(2), max_length=2
    )
    geo_country_name: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128
    )
    geo_region: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)
    geo_city: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)


class EventLog(ClientTracking):
    event_code: int = Field(sa_type=EventCode)
    event_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    event_desc: Optional[str] = Field(default=None, sa_column=Column(Text))


class SystemLog(EventLog, table=True):
    # The log is read newest first, in time windows; at millions of rows
    # (tx.wtf) those reads need the index.
    __table_args__ = (Index("ix_systemlog_event_time", "event_time"),)

    user_id: Optional[int] = Field(default=None, foreign_key="user.id")
    auth_user_id: Optional[int] = Field(default=None, foreign_key="user.id")


class AuthorizedSession(ClientTracking, table=True):
    uuid: Optional[str] = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_type=String(48),
        max_length=48,
        unique=True,
        index=True,
    )
    user_id: int = Field(foreign_key="user.id")
    hashed_secret: str = Field(sa_type=String(64), max_length=64)
    active: Optional[bool] = True
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True)),
        default_factory=lambda: datetime.now(timezone.utc) + timedelta(hours=1),
    )
    # Set when the session was minted by exchanging an OIDC access token at
    # POST /user/login/oidc rather than by a password login. The id is what
    # revoking that application's grant uses to sign these sessions out too;
    # the name is a snapshot for the sessions screen, so a session still says
    # which app holds it after the client is renamed or deleted.
    oidc_client_id: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64, index=True
    )
    oidc_client_name: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )


class GroupPermission(SystemObject, table=True):
    group_id: int = Field(index=True, foreign_key="group.id")
    permission_code: int = Field(
        sa_column=Column("permission_code", Integer, nullable=False)
    )

    __table_args__ = (
        UniqueConstraint("group_id", "permission_code", name="uix_group_permission"),
    )


#
# OIDC identity-provider flow models (authorization-code + PKCE)
#
# These back the OpenID Connect authorization-code flow (see
# docs/roadmap/OIDC_PROVIDER_DESIGN.md and txwtf.core.oidc_flow). Secrets, raw
# authorization codes, and opaque access tokens are NEVER stored in the clear:
# client secrets are werkzeug hashes, codes and tokens are stored as their
# SHA-256 hex digests so a database leak cannot be replayed against the IdP.
#


class OIDCClient(SystemObject, table=True):
    """A registered relying party (RP / OAuth client).

    Confidential clients authenticate at the token endpoint with a client
    secret (``client_secret_basic`` or ``client_secret_post``). The secret is
    stored only as a werkzeug hash; the raw secret is returned exactly once at
    registration time. ``redirect_uris`` holds the newline-separated allow-list
    that the authorization endpoint matches EXACTLY (no prefix/substring match)
    to prevent open-redirect and code-interception attacks.
    """

    client_id: str = Field(index=True, unique=True, sa_type=String(64), max_length=64)
    # Nullable to leave room for future public (PKCE-only) clients; this PR
    # treats every client as confidential and always sets a hash.
    client_secret_hash: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    client_name: str = Field(sa_type=String(256), max_length=256)
    # Newline-separated exact redirect URI allow-list.
    redirect_uris: str = Field(sa_type=Text())
    allowed_scopes: str = Field(
        default="openid profile email groups",
        sa_type=String(512),
        max_length=512,
    )
    is_confidential: bool = Field(default=True)
    # Newline-separated exact allow-list of URIs the RP may be sent back to
    # after RP-initiated logout. Matched exactly, for the same reason
    # ``redirect_uris`` is: an unvalidated post-logout redirect is an open
    # redirect wearing a different hat.
    post_logout_redirect_uris: Optional[str] = Field(default=None, sa_type=Text())
    # Where to POST a logout token when the user's session ends elsewhere
    # (OpenID Connect Back-Channel Logout 1.0). NULL means this client is not
    # notified -- logout stays local to whichever RP the user clicked in.
    backchannel_logout_uri: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    # Per-client override of the deployment-wide OIDC subject format
    # ("legacy" | "uuid" | "federated"). NULL means "use the global setting".
    # This exists so a deployment can move new relying parties onto globally
    # unique subjects without breaking the account links of ones already
    # onboarded against `str(user.id)`. See docs/roadmap/FEDERATED_AUTH.md.
    subject_format: Optional[str] = Field(
        default=None, sa_type=String(16), max_length=16
    )
    # RFC 7591 ``logo_uri``: the RP's logo, rendered on the authorize-flow
    # login/2FA/consent pages next to "to continue to <client_name>", so a
    # user bounced here from a relying party understands why they are on
    # tx.wtf. https-only, enforced in core at every write path -- the pages
    # interpolate it into an <img src> shown to a user about to type a
    # password. NULL means no logo; the pages fall back to name-only.
    logo_uri: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    # Bounded per-client theming for the authorize-flow pages, so N different
    # relying parties each get their own branded sign-in without any of them
    # being able to inject arbitrary CSS onto the page where users type a
    # password (that would be a phishing / UI-redress vector). All enforced in
    # core validation at every write path:
    #   * background_uri       -- https image, CSS background (img-src https:)
    #   * background_video_uri -- https looping <video> background (media-src)
    #   * bg_color / accent_color -- a STRICT hex/rgb(a) token, never free CSS
    # NULL on all four => the page keeps its default dark theme.
    background_uri: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    background_video_uri: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    bg_color: Optional[str] = Field(default=None, sa_type=String(32), max_length=32)
    accent_color: Optional[str] = Field(default=None, sa_type=String(32), max_length=32)
    # An application an administrator vouches for as part of tx.wtf itself
    # (the native and terminal clients). Only these may hold the ``txwtf.api``
    # scope, whose access tokens can be exchanged for a full API session at
    # POST /user/login/oidc. Set only by an administrator (CLI or admin API);
    # dynamic registration can never set it, because a third-party relying
    # party must not be able to mint a session that acts as the user.
    is_first_party: bool = Field(default=False)
    # Opt-in for the Device Authorization Grant (RFC 8628), for clients with no
    # browser of their own (terminals, SSH sessions). Off by default: the grant
    # is the one most exposed to phishing (an attacker starts a flow and sends
    # the victim the code), so a client gets it only when an operator asks.
    allow_device_grant: bool = Field(default=False)
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class OIDCDeviceAuthorization(SystemObject, table=True):
    """One Device Authorization Grant request (RFC 8628).

    Created at ``/oauth/device_authorization``. The device polls the token
    endpoint with the ``device_code`` while the user enters the ``user_code``
    at ``/oauth/device`` in a browser, signs in and approves. Both codes are
    stored only as SHA-256 digests, like every other credential here.

    ``ref_hash`` is the digest of a random handle issued to the browser once
    the user code has been entered (a rate-limited step). The sign-in pages
    carry that handle rather than the user code, so none of them can be used
    to guess user codes outside the rate limit.

    ``status`` moves ``pending`` -> ``approved`` | ``denied`` and, for an
    approval, ``approved`` -> ``consumed`` when the device redeems it. Each
    transition is a conditional UPDATE, so a code is approved and redeemed at
    most once.
    """

    __tablename__ = "oidc_device_authorization"

    device_code_hash: str = Field(
        index=True, unique=True, sa_type=String(64), max_length=64
    )
    user_code_hash: str = Field(index=True, sa_type=String(64), max_length=64)
    ref_hash: Optional[str] = Field(
        default=None, index=True, sa_type=String(64), max_length=64
    )
    client_id: str = Field(index=True, sa_type=String(64), max_length=64)
    scope: str = Field(sa_type=String(512), max_length=512)
    status: str = Field(default="pending", sa_type=String(16), max_length=16)
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    auth_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Minimum seconds between polls. Grows by 5 on every slow_down (RFC 8628
    # §3.5), which is how a client that ignores it is throttled.
    interval: int = Field(default=5)
    last_poll_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )


class OIDCSigningKey(SystemObject, table=True):
    """A signing key, one row per ``kid``: RSA for ID tokens, Ed25519 for calls.

    Rotation needs more than one key alive at a time: an ID token signed by the
    outgoing key must keep verifying until it expires, and relying parties
    cache the JWKS. So every key that could still have live tokens stays
    published, and only the newest one signs.

    ``retired_time`` marks when a key stopped signing; it remains in the JWKS
    until ``expires_time``, after which it is no longer published and may be
    deleted.

    ``purpose`` says what a key signs: ``oidc`` (RS256 ID tokens, published at
    ``/.well-known/jwks.json``) or ``calls`` (EdDSA call tokens, published at
    ``/calls/keys``; docs/roadmap/CALLS_AND_GUESTS.md, C1e). A calls key signs
    nothing before ``not_before``, so a relay's copy of the key set has caught
    up by the time it does; its predecessor's ``retired_time`` is that moment.
    """

    __tablename__ = "oidc_signing_key"

    kid: str = Field(index=True, unique=True, sa_type=String(64), max_length=64)
    private_pem: str = Field(sa_type=Text())
    algorithm: str = Field(default="RS256", sa_type=String(16), max_length=16)
    purpose: str = Field(
        default="oidc",
        sa_column=Column(String(16), nullable=False, server_default="oidc", index=True),
    )
    # NULL: signs from creation.
    not_before: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    # NULL while this is the active signing key.
    retired_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # When the key stops being published in the JWKS. NULL for the active key.
    expires_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class OIDCConsent(SystemObject, table=True):
    """A user's standing grant to a relying party.

    Without this the consent screen appears on every single authorization,
    which makes ``prompt=none`` impossible and trains users to click through.
    A row records the scopes the user actually approved; a later request whose
    scopes are a subset is honoured silently, anything wider re-prompts.
    """

    __tablename__ = "oidc_consent"

    user_id: int = Field(foreign_key="user.id", index=True)
    client_id: str = Field(index=True, sa_type=String(64), max_length=64)
    # Space-delimited, the scopes granted at the time of consent.
    scope: str = Field(sa_type=String(512), max_length=512)
    granted_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    revoked: bool = Field(default=False)


class OIDCAuthorizationCode(SystemObject, table=True):
    """A single-use authorization code minted at ``/oauth/authorize``.

    Only the SHA-256 hex digest of the raw code is persisted. The code is
    short-lived (~60s), bound to the issuing client, redirect URI, and PKCE
    ``code_challenge``, and is atomically marked ``used`` on the first
    successful token exchange so it can never be replayed.
    """

    __tablename__ = "oidc_authorization_code"

    code_hash: str = Field(index=True, unique=True, sa_type=String(64), max_length=64)
    client_id: str = Field(index=True, sa_type=String(64), max_length=64)
    user_id: int = Field(foreign_key="user.id", index=True)
    redirect_uri: str = Field(sa_type=String(1024), max_length=1024)
    scope: str = Field(sa_type=String(512), max_length=512)
    nonce: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    code_challenge: str = Field(sa_type=String(256), max_length=256)
    code_challenge_method: str = Field(default="S256", sa_type=String(8), max_length=8)
    auth_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    expires_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    used: bool = Field(default=False)


class OIDCToken(SystemObject, table=True):
    """An opaque, revocable access token issued at ``/oauth/token``.

    The access token is a random opaque string; only its SHA-256 hex digest is
    stored so ``/oauth/userinfo`` can resolve it while a database leak cannot.
    """

    __tablename__ = "oidc_token"

    token_hash: str = Field(index=True, unique=True, sa_type=String(64), max_length=64)
    client_id: str = Field(index=True, sa_type=String(64), max_length=64)
    user_id: int = Field(foreign_key="user.id", index=True)
    scope: str = Field(sa_type=String(512), max_length=512)
    # Row id of the OIDCAuthorizationCode this token descends from, so a code
    # replay can revoke everything the code ever produced (RFC 6749 §4.1.2).
    # Nullable for tokens minted before this column existed.
    code_id: Optional[int] = Field(default=None, index=True)
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    revoked: bool = Field(default=False)


class OIDCRefreshToken(SystemObject, table=True):
    """A rotating refresh token (RFC 6749 §6), granted with ``offline_access``.

    Stored hash-only like access tokens. Every use rotates the token: the
    presented token is atomically marked ``used`` and a successor sharing its
    ``family_id`` is minted. Presenting a ``used`` token again is treated as
    theft (refresh-token-rotation reuse detection) and revokes the entire
    family. ``auth_time`` preserves the end user's original authentication time
    so ID tokens minted on refresh carry it unchanged (OIDC Core §12.2), and
    ``scope`` is the original grant that refreshed access tokens may narrow but
    never exceed.
    """

    __tablename__ = "oidc_refresh_token"

    token_hash: str = Field(index=True, unique=True, sa_type=String(64), max_length=64)
    client_id: str = Field(index=True, sa_type=String(64), max_length=64)
    user_id: int = Field(foreign_key="user.id", index=True)
    scope: str = Field(sa_type=String(512), max_length=512)
    # All rotations descended from one authorization share this id so reuse of
    # any superseded token can revoke every live descendant at once.
    family_id: str = Field(index=True, sa_type=String(64), max_length=64)
    # Row id of the issuing OIDCAuthorizationCode (inherited across rotations)
    # so a code replay can revoke the family too (RFC 6749 §4.1.2).
    code_id: Optional[int] = Field(default=None, index=True)
    auth_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    used: bool = Field(default=False)
    revoked: bool = Field(default=False)


#
# Bank and Market models
#


class Currency(SystemObject, table=True):
    symbol: str = Field(sa_column=Column(String(16), unique=True))
    description: str = Field(default="", sa_column=Column(String(255)))
    user_id: Optional[int] = Field(foreign_key="user.id", default=0)  # owner
    decimal_precision: int = Field(default=8)  # Number of decimal places to display


class BankAccount(SystemObject, table=True):
    user_id: Optional[int] = Field(foreign_key="user.id", default=0)
    name: Optional[str] = Field(sa_column=Column(String(255)))
    enabled: bool = Field(default=True)


class BankAccountCurrency(SQLModel, table=True):
    account_id: int = Field(foreign_key="bankaccount.id", primary_key=True)
    currency_id: int = Field(foreign_key="currency.id", primary_key=True)
    allow_negative: bool = Field(default=False)
    negative_limit: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )


class LedgerEntry(SystemObject, table=True):
    account_id: int = Field(foreign_key="bankaccount.id")
    currency_id: int = Field(foreign_key="currency.id")
    is_credit: bool
    amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    timestamp: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    counterparty: Optional[int] = Field(default=None)


class ExchangeLog(SystemObject, table=True):
    timestamp: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    from_account_id: int
    to_account_id: int
    from_currency_id: int
    to_currency_id: int
    from_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    to_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    from_fee: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    to_fee: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    exchange_rate: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )


class LimitOrder(SystemObject, table=True):
    account_id: int = Field(foreign_key="bankaccount.id")
    escrow_account_id: int = Field(foreign_key="bankaccount.id")
    currency_id: int = Field(foreign_key="currency.id")
    exchange_currency_id: int = Field(foreign_key="currency.id")
    amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    exchange_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    price: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    fill_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    cancelled: bool = Field(default=False)
    create_timestamp: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    fill_timestamp: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


#
# Wallet integration models
#


class WalletType(str, PyEnum):
    """Type of external wallet integration."""

    BITCOIN_RPC = "bitcoin_rpc"


class DepositStatus(str, PyEnum):
    """Lifecycle states for external deposits."""

    PENDING_CONFIRMATION = "pending_confirmation"
    CONFIRMED = "confirmed"
    CREDITED = "credited"
    FAILED = "failed"


class WithdrawalStatus(str, PyEnum):
    """Lifecycle states for external withdrawals."""

    PENDING_APPROVAL = "pending_approval"
    PENDING_2FA = "pending_2fa"
    APPROVED = "approved"
    PROCESSING = "processing"
    BROADCAST = "broadcast"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class EmailVerificationPurpose(str, PyEnum):
    """Purpose for email verification codes."""

    EMAIL_VERIFY = "email_verify"
    WITHDRAWAL_2FA = "withdrawal_2fa"
    PASSWORD_RESET = "password_reset"
    # Second factor at login (#16); append only -- Postgres stores the member
    # NAME in a native enum type and the migration adds it by name.
    LOGIN_2FA = "login_2fa"


class WalletConfig(SystemObject, table=True):
    """Configuration for on-chain wallet RPC connectivity per currency."""

    currency_symbol: str = Field(sa_type=String(16), unique=True, index=True)
    wallet_type: WalletType = Field(default=WalletType.BITCOIN_RPC)
    rpc_host: str = Field(sa_type=String(256), default="127.0.0.1")
    rpc_port: int = Field(default=8332)
    rpc_user: str = Field(sa_type=String(256), default="")
    rpc_password: str = Field(sa_type=String(256), default="")
    wallet_name: Optional[str] = Field(sa_type=String(256), default=None)
    required_confirmations: int = Field(default=6)
    default_fee_rate: Decimal = Field(
        default=Decimal("0.0001"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    min_fee_rate: Decimal = Field(
        default=Decimal("0.00001"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    max_fee_rate: Decimal = Field(
        default=Decimal("0.01"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    min_deposit: Decimal = Field(
        default=Decimal("0.0001"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    min_withdrawal: Decimal = Field(
        default=Decimal("0.0001"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    max_withdrawal: Decimal = Field(
        default=Decimal("0"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
        description="0 means unlimited",
    )
    system_auto_approve_threshold: Decimal = Field(
        default=Decimal("0.1"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    verification_required_for_withdrawals: bool = Field(default=False)
    enabled: bool = Field(default=False)
    hot_wallet_loaded: bool = Field(default=False)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: datetime = Field(
        sa_column=Column(
            DateTime(timezone=True),
            server_default=func.now(),
            onupdate=func.now(),
        )
    )


class WalletEndpoint(SystemObject, table=True):
    """Redundant RPC endpoint configuration for a wallet."""

    wallet_config_id: int = Field(foreign_key="walletconfig.id", index=True)
    label: Optional[str] = Field(sa_type=String(64), default=None)
    rpc_host: str = Field(sa_type=String(256), default="127.0.0.1")
    rpc_port: int = Field(default=8332)
    rpc_user: str = Field(sa_type=String(256), default="")
    rpc_password: str = Field(sa_type=String(256), default="")
    wallet_name: Optional[str] = Field(sa_type=String(256), default=None)

    priority: int = Field(default=0, description="Lower values are selected first")
    weight: int = Field(
        default=1, description="Relative capacity within a priority tier"
    )
    healthy: bool = Field(default=True)
    disabled: bool = Field(default=False)
    fail_count: int = Field(default=0)
    cooldown_expires_at: Optional[datetime] = Field(default=None)
    last_error: Optional[str] = Field(sa_type=String(512), default=None)

    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: datetime = Field(
        sa_column=Column(
            DateTime(timezone=True),
            server_default=func.now(),
            onupdate=func.now(),
        )
    )


class DepositAddress(SystemObject, table=True):
    """Generated deposit addresses per user per currency."""

    __table_args__ = (UniqueConstraint("address", name="uix_deposit_address"),)

    user_id: int = Field(foreign_key="user.id", index=True)
    currency_symbol: str = Field(sa_type=String(16), index=True)
    address: str = Field(sa_type=String(256), index=True)
    derivation_path: Optional[str] = Field(sa_type=String(64), default=None)
    address_index: Optional[int] = Field(default=None)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    last_checked_at: Optional[datetime] = Field(default=None)
    expires_at: Optional[datetime] = Field(default=None)
    active: bool = Field(default=True)
    archived: bool = Field(default=False)


class ExternalDeposit(SystemObject, table=True):
    """Tracks incoming on-chain deposits."""

    __table_args__ = (
        UniqueConstraint("tx_hash", "vout_index", name="uix_deposit_txid_vout"),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    deposit_address_id: int = Field(foreign_key="depositaddress.id", index=True)
    currency_symbol: str = Field(sa_type=String(16), index=True)
    tx_hash: str = Field(sa_type=String(128), index=True)
    vout_index: int = Field(default=0)
    amount: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))
    confirmations: int = Field(default=0)
    required_confirmations: int = Field(default=6)
    block_hash: Optional[str] = Field(sa_type=String(128), default=None)
    block_height: Optional[int] = Field(default=None)
    status: DepositStatus = Field(
        default=DepositStatus.PENDING_CONFIRMATION, index=True
    )
    credited_ledger_entry_id: Optional[int] = Field(
        foreign_key="ledgerentry.id", default=None
    )
    credited_account_id: Optional[int] = Field(
        foreign_key="bankaccount.id", default=None
    )
    detected_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    confirmed_at: Optional[datetime] = Field(default=None)
    credited_at: Optional[datetime] = Field(default=None)
    error_message: Optional[str] = Field(sa_type=String(1024), default=None)


class ExternalWithdrawal(SystemObject, table=True):
    """Tracks outgoing withdrawals to external wallets."""

    user_id: int = Field(foreign_key="user.id", index=True)
    account_id: int = Field(foreign_key="bankaccount.id", index=True)
    currency_symbol: str = Field(sa_type=String(16), index=True)
    to_address: str = Field(sa_type=String(256))
    amount: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))
    network_fee: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))
    total_deducted: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))
    estimated_fee_rate: Decimal = Field(
        default=Decimal("0"),
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    user_fee_override: Optional[Decimal] = Field(
        default=None,
        sa_column=Column(DECIMAL(precision=28, scale=10)),
    )
    status: WithdrawalStatus = Field(
        default=WithdrawalStatus.PENDING_APPROVAL, index=True
    )
    auto_approved: bool = Field(default=False)
    approved_by_user_id: Optional[int] = Field(foreign_key="user.id", default=None)
    requires_2fa: bool = Field(default=False)
    twofa_verified: bool = Field(default=False)
    twofa_code_id: Optional[int] = Field(
        foreign_key="emailverification.id", default=None
    )
    tx_hash: Optional[str] = Field(sa_type=String(128), index=True, default=None)
    confirmations: int = Field(default=0)
    block_hash: Optional[str] = Field(sa_type=String(128), default=None)
    block_height: Optional[int] = Field(default=None)
    debit_ledger_entry_id: Optional[int] = Field(
        foreign_key="ledgerentry.id", default=None
    )
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    approved_at: Optional[datetime] = Field(default=None)
    broadcast_at: Optional[datetime] = Field(default=None)
    confirmed_at: Optional[datetime] = Field(default=None)
    cancelled_at: Optional[datetime] = Field(default=None)
    error_message: Optional[str] = Field(sa_type=String(1024), default=None)
    retry_count: int = Field(default=0)


class UserWalletSettings(SystemObject, table=True):
    """Per-user wallet settings such as thresholds and preferences."""

    __table_args__ = (
        UniqueConstraint("user_id", "currency_symbol", name="uix_user_wallet_settings"),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    currency_symbol: str = Field(sa_type=String(16))
    auto_approve_threshold: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    require_2fa_for_withdrawals: bool = Field(default=False)
    email_on_deposit_detected: bool = Field(default=True)
    email_on_deposit_confirmed: bool = Field(default=True)
    email_on_withdrawal_approved: bool = Field(default=True)
    email_on_withdrawal_confirmed: bool = Field(default=True)
    default_withdrawal_address: Optional[str] = Field(sa_type=String(256), default=None)


class EmailVerification(SystemObject, table=True):
    """Email verification tokens used for onboarding and wallet flows."""

    user_id: int = Field(foreign_key="user.id", index=True)
    email: str = Field(sa_type=String(256))
    purpose: EmailVerificationPurpose = Field(index=True)
    code: str = Field(sa_type=String(32))
    code_hash: str = Field(sa_type=String(128))
    related_id: Optional[int] = Field(default=None)
    related_type: Optional[str] = Field(sa_type=String(64), default=None)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True)))
    attempts: int = Field(default=0)
    max_attempts: int = Field(default=5)
    verified: bool = Field(default=False)
    # timezone=True as migration h7i8j9k0l2 creates it. Without it,
    # create_all made a naive column that PostgreSQL refused aware
    # datetimes for (login 2FA, password reset).
    verified_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    ip_address: Optional[str] = Field(sa_type=String(64), default=None)


class EmailConfig(SystemObject, table=True):
    """Email configuration stored in the database for wallet features."""

    smtp_host: str = Field(sa_type=String(256), default="localhost")
    smtp_port: int = Field(default=587)
    smtp_user: Optional[str] = Field(sa_type=String(256), default=None)
    smtp_password: Optional[str] = Field(sa_type=String(256), default=None)
    smtp_use_tls: bool = Field(default=True)
    smtp_use_ssl: bool = Field(default=False)
    from_email: str = Field(sa_type=String(256), default="noreply@tx.wtf")
    from_name: str = Field(sa_type=String(256), default="TX.WTF")
    reply_to_email: Optional[str] = Field(sa_type=String(256), default=None)
    max_emails_per_minute: int = Field(default=60)
    max_emails_per_user_per_hour: int = Field(default=10)
    verification_code_length: int = Field(default=6)
    verification_code_expiry_minutes: int = Field(default=15)
    email_enabled: bool = Field(default=False)
    verification_required_for_withdrawals: bool = Field(default=False)
    updated_at: datetime = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )


#
# Loan models
#


class LoanOffer(SystemObject, table=True):
    """
    A loan offer created by a lender, waiting for a borrower to accept.
    """

    lender_user_id: int = Field(foreign_key="user.id")
    lender_account_id: int = Field(foreign_key="bankaccount.id")
    currency_id: int = Field(foreign_key="currency.id")
    principal_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    interest_rate: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )  # Annual rate as decimal
    term_days: int = Field(default=30)
    interest_type: int = Field(default=1)  # 1=SIMPLE, 2=COMPOUND
    compound_period_days: int = Field(default=30)  # For compound interest
    min_collateral_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    collateral_currency_id: int = Field(foreign_key="currency.id")
    description: str = Field(default="", sa_column=Column(String(1024)))
    status: int = Field(default=1)  # 1=OPEN, 2=ACCEPTED, 3=CANCELLED, 4=EXPIRED
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class Loan(SystemObject, table=True):
    """
    An active or completed loan between a borrower and lender.
    """

    offer_id: Optional[int] = Field(default=None, foreign_key="loanoffer.id")
    borrower_user_id: int = Field(foreign_key="user.id")
    borrower_account_id: int = Field(foreign_key="bankaccount.id")
    lender_user_id: int = Field(foreign_key="user.id")
    lender_account_id: int = Field(foreign_key="bankaccount.id")
    currency_id: int = Field(foreign_key="currency.id")
    principal_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    interest_rate: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    term_days: int = Field(default=30)
    interest_type: int = Field(default=1)  # 1=SIMPLE, 2=COMPOUND
    compound_period_days: int = Field(default=30)
    collateral_currency_id: int = Field(foreign_key="currency.id")
    collateral_amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    escrow_account_id: int = Field(foreign_key="bankaccount.id")
    total_interest: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    total_due: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    amount_paid: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    principal_paid: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    interest_paid: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    status: int = Field(
        default=1
    )  # 1=PENDING, 2=ACTIVE, 3=PAID_OFF, 4=DEFAULTED, 5=CANCELLED
    forgiven: bool = Field(default=False)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    funded_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    due_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    paid_off_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    defaulted_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    last_payment_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class LoanPayment(SystemObject, table=True):
    """
    A payment made towards a loan.
    """

    loan_id: int = Field(foreign_key="loan.id")
    amount: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    principal_portion: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    interest_portion: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    paid_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class Candlestick(SystemObject, table=True):
    """
    Precomputed candlestick (OHLCV) data for a trading pair.
    Each record represents one time interval for a specific base/quote pair.
    """

    __table_args__ = (
        UniqueConstraint(
            "base_currency_id",
            "quote_currency_id",
            "interval_minutes",
            "timestamp",
            name="uq_candlestick_pair_interval_time",
        ),
    )

    base_currency_id: int = Field(foreign_key="currency.id", index=True)
    quote_currency_id: int = Field(foreign_key="currency.id", index=True)
    interval_minutes: int = Field(index=True)  # 1, 5, 15, 60, 240, 1440 (1D), etc.
    timestamp: datetime = Field(
        sa_column=Column(DateTime(timezone=True), index=True)
    )  # Start of the candle

    open_price: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    high_price: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    low_price: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    close_price: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    volume: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )  # Volume in base currency
    quote_volume: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )  # Volume in quote currency
    trade_count: int = Field(default=0)  # Number of trades in this candle

    # Last exchange log id processed for this candle (for incremental updates)
    last_exchange_log_id: Optional[int] = Field(default=None)


#
# API Request Logging
#


class RequestLog(ClientTracking, table=True):
    """
    Logs API requests for statistics and monitoring.
    """

    timestamp: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True)
    )
    method: str = Field(default="GET", sa_type=String(16), max_length=16)
    status_code: int = Field(default=200)
    response_time_ms: float = Field(default=0.0)  # Response time in milliseconds
    user_id: Optional[int] = Field(default=None, foreign_key="user.id")
    request_size: int = Field(default=0)  # Request body size in bytes
    response_size: int = Field(default=0)  # Response body size in bytes


#
# Traffic series (docs/roadmap/TRAFFIC_ANALYTICS.md, TA2)
#


class TrafficPointBase(SQLModel):
    """One series' aggregate over one time bucket.

    ``series`` is a name such as ``requests`` or ``bytes.out``; ``labels`` is
    its label set in canonical form (``key=value`` pairs sorted by key, joined
    with ``,``; empty for none). ``count``, ``sum``, ``min`` and ``max`` keep
    averages and rates exact through downsampling.

    Rows are insert-only. Several nodes (or two flushes of one) can write the
    same series, labels and bucket; readers and the rollup sum them. That keeps
    writes a plain INSERT on SQLite, MySQL and PostgreSQL alike.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    series: str = Field(sa_type=String(64), max_length=64, index=True)
    labels: str = Field(default="", sa_type=String(256), max_length=256)
    bucket_start: datetime = Field(sa_type=DateTime(timezone=True), index=True)
    count: int = Field(default=0, sa_type=BigInteger)
    sum: float = Field(default=0.0)
    min: Optional[float] = Field(default=None)
    max: Optional[float] = Field(default=None)
    #: Counts per fixed bucket (txwtf.core.traffic.HISTOGRAMS), comma
    #: separated, for the series that keep a histogram (latency_ms).
    hist: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)


class TrafficPoint10s(TrafficPointBase, table=True):
    """10-second buckets, written by every node; kept two days."""

    __tablename__ = "traffic_point_10s"


class TrafficPoint1m(TrafficPointBase, table=True):
    """Minute buckets, rolled up from the 10-second ones; kept a month."""

    __tablename__ = "traffic_point_1m"


class TrafficPoint1h(TrafficPointBase, table=True):
    """Hour buckets, rolled up from the minute ones; kept three years."""

    __tablename__ = "traffic_point_1h"


#
# Cached Statistics
#


class CachedStatistic(SystemObject, table=True):
    """
    Stores precomputed statistics that are updated by background jobs.
    Each stat is identified by a category and key, e.g., category='exchange', key='24h_volume_USD'.
    """

    __table_args__ = (
        UniqueConstraint(
            "category",
            "stat_key",
            "period_start",
            name="uq_cached_stat_category_key_period",
        ),
    )

    category: str = Field(
        sa_type=String(64), max_length=64, index=True
    )  # e.g., 'exchange', 'transfer', 'api', 'user'
    stat_key: str = Field(
        sa_type=String(128), max_length=128, index=True
    )  # e.g., '24h_volume', 'total_trades', 'active_users'
    period_start: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )  # Start of period (null for all-time)
    period_end: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )  # End of period

    # Value can be stored as numeric or JSON (for complex stats like time series)
    numeric_value: Optional[Decimal] = Field(
        default=None, sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    # Use TEXT (off-row) so MySQL's 65535-byte row-size limit isn't blown by
    # a VARCHAR(16384) under utf8mb4 (16384 * 4 = 65536 > 65535).
    json_value: Optional[str] = Field(
        default=None, sa_type=Text
    )  # For complex data structures

    # Metadata
    computed_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


#
# User-Created Stream models
#


class Stream(SystemObject, table=True):
    """
    User-created event stream.

    Streams allow users to create their own channels for real-time
    communication with other users they invite.
    """

    # Stream identification
    name: str = Field(index=True, sa_type=String(100), max_length=100)
    slug: str = Field(
        index=True, unique=True, sa_type=String(100), max_length=100
    )  # URL-safe identifier
    description: Optional[str] = Field(
        default=None, sa_type=String(500), max_length=500
    )

    # Ownership
    owner_id: int = Field(foreign_key="user.id", index=True)
    owner_group_id: Optional[int] = Field(default=None, foreign_key="group.id")

    # Visibility and access
    visibility: StreamVisibility = Field(default=StreamVisibility.PRIVATE)

    # Settings
    max_subscribers: Optional[int] = Field(default=None)  # None = unlimited
    message_retention_hours: Optional[int] = Field(default=24)  # None = forever
    allow_anonymous_read: bool = Field(default=False)

    # Status
    enabled: bool = Field(default=True)

    # Timestamps
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: datetime = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )


class StreamSubscriber(SystemObject, table=True):
    """
    Association between users and streams they're subscribed to.

    Tracks who can access a stream and with what permissions.
    """

    __table_args__ = (
        UniqueConstraint("stream_id", "user_id", name="uix_stream_subscriber"),
    )

    stream_id: int = Field(foreign_key="stream.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)

    # Permissions granted to this subscriber
    can_read: bool = Field(default=True)
    can_write: bool = Field(default=False)
    can_invite: bool = Field(default=False)
    can_manage: bool = Field(default=False)

    # Invitation tracking
    invited_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    invited_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )

    # Status
    accepted: bool = Field(default=False)  # For invitation-based streams
    accepted_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class StreamInvitation(SystemObject, table=True):
    """
    Pending invitation to join a stream.

    Used when stream visibility is PRIVATE and users must be invited.
    """

    __table_args__ = (
        UniqueConstraint("stream_id", "invitee_id", name="uix_stream_invitation"),
    )

    stream_id: int = Field(foreign_key="stream.id", index=True)
    invitee_id: int = Field(foreign_key="user.id", index=True)
    inviter_id: int = Field(foreign_key="user.id")

    # Permissions to grant upon acceptance
    grant_read: bool = Field(default=True)
    grant_write: bool = Field(default=False)
    grant_invite: bool = Field(default=False)

    # Invitation message
    message: Optional[str] = Field(default=None, sa_type=String(500), max_length=500)

    # Status
    status: StreamInvitationStatus = Field(default=StreamInvitationStatus.PENDING)
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    # Timestamps
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    responded_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class Notification(SystemObject, table=True):
    """
    User notification for events like transfers, orders, and loans.

    Notifications are stored in the database and delivered via WebSocket
    to the user's notification channel.
    """

    user_id: int = Field(foreign_key="user.id", index=True)
    notification_type: NotificationType = Field(index=True)
    message: str = Field(sa_type=String(1024), max_length=1024)
    viewed: bool = Field(default=False, index=True)

    # Optional reference to related objects
    related_id: Optional[int] = Field(
        default=None
    )  # ID of related object (order, loan, etc.)
    related_type: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64
    )  # Type of related object

    # Additional data as JSON string
    extra_data: Optional[str] = Field(
        default=None, sa_type=String(4096), max_length=4096
    )

    # Timestamps
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True)
    )
    viewed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


# =============================================================================
# Social Media Models
# =============================================================================


class Post(SystemObject, table=True):
    """
    A social media post (tweet-equivalent).

    Supports hierarchical threading via reply_to_id and repost_id.
    Posts can have various visibility levels and can include attachments.
    """

    # Author
    user_id: int = Field(foreign_key="user.id", index=True)

    # Content
    content: str = Field(sa_type=String(4096), max_length=4096)  # Raw markdown
    content_html: Optional[str] = Field(default=None, sa_type=Text())  # Rendered HTML

    # Visibility
    visibility: PostVisibility = Field(default=PostVisibility.PUBLIC, index=True)

    # Threading - reply_to_id for direct replies, thread_root_id for the original post
    reply_to_id: Optional[int] = Field(default=None, foreign_key="post.id", index=True)
    repost_id: Optional[int] = Field(default=None, foreign_key="post.id", index=True)
    thread_root_id: Optional[int] = Field(
        default=None, foreign_key="post.id", index=True
    )

    # Group visibility (when visibility=GROUP)
    visible_to_group_id: Optional[int] = Field(default=None, foreign_key="group.id")

    # Soft delete
    deleted: bool = Field(default=False, index=True)
    deleted_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    # Denormalized counts for performance (updated via triggers or application logic)
    reply_count: int = Field(default=0)
    repost_count: int = Field(default=0)
    reaction_count: int = Field(default=0)
    view_count: int = Field(default=0)

    # Like/dislike scoring (POST_TYPES feature) — like_count tracks positive
    # reactions for scoring, dislike_count is the new thumbs-down signal.
    like_count: int = Field(default=0)
    dislike_count: int = Field(default=0)

    # Tipping (POST_TYPES feature)
    tip_count: int = Field(default=0)
    tip_total_scrip: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    # Paid/locked content (POST_TYPES feature)
    is_paid_content: bool = Field(default=False, index=True)
    price_scrip: Optional[Decimal] = Field(
        default=None, sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    unlock_count: int = Field(default=0)
    revenue_scrip: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    # Tip/revenue visibility toggles (POST_TYPES feature)
    show_tip_total: bool = Field(default=True)
    show_revenue_total: bool = Field(default=False)

    # Disappearing posts (POST_TYPES feature)
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )
    is_ephemeral: bool = Field(default=False, index=True)

    # Paid promotions (POST_TYPES feature)
    is_promoted: bool = Field(default=False, index=True)
    promoted_until: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    promotion_tier: Optional[str] = Field(
        default=None, sa_type=String(16), max_length=16
    )

    # Timestamps
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class Emoji(SystemObject, table=True):
    """
    Emoji for reactions.

    Supports both Unicode emojis and custom image-based emojis.
    """

    name: str = Field(
        sa_type=String(64), max_length=64, unique=True, index=True
    )  # :emoji_name:
    shortcode: str = Field(
        sa_type=String(64), max_length=64, unique=True, index=True
    )  # Short identifier
    url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )  # Custom image URL
    unicode: Optional[str] = Field(
        default=None, sa_type=String(16), max_length=16
    )  # Unicode emoji

    # This instance's own copy of an image emoji (txwtf/core/emoji_images.py).
    # ``source_url`` is where the image came from: a Slack export's
    # emoji.slack-edge.com URL, or the URL its owner gave. Its bytes are
    # copied once into the storage backend under ``image_storage_key`` and
    # served by GET /social/emojis/{id}/image, which ``url`` then names.
    source_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    image_storage_key: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    image_mime_type: Optional[str] = Field(
        default=None, sa_type=String(32), max_length=32
    )
    image_sha256: Optional[str] = Field(default=None, sa_type=String(64), max_length=64)
    # The last attempt to copy ``source_url`` and, when it failed, why. A
    # failure holds off another attempt from an image request for a while.
    image_fetch_attempted_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    image_fetch_error: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    description: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    added_by_user_id: Optional[int] = Field(default=None, foreign_key="user.id")
    enabled: bool = Field(default=True)

    # Soft-delete flag for custom emojis removed by their owner.
    deleted: bool = Field(default=False, index=True)

    # Whether this is a custom (user-supplied image) emoji as opposed to a
    # built-in unicode emoji created lazily for reactions. Custom emojis show
    # up in the user-facing emoji manager and are rendered in post content.
    custom: bool = Field(default=False)

    # Ownership - the user who created a custom emoji owns it and can transfer
    # ownership to another user or to a group for shared ownership (mirrors Tag).
    owner_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )
    owner_group_id: Optional[int] = Field(
        default=None, foreign_key="group.id", index=True
    )

    # Pinned post - example usage, set by owner/admin
    pinned_post_id: Optional[int] = Field(default=None, foreign_key="post.id")

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class OwnershipLedger(SystemObject, table=True):
    """
    Tracks ownership changes for emojis and hashtags over time.

    Each row records a single ownership transfer event, creating an audit trail.
    """

    entity_type: str = Field(
        sa_type=String(16), max_length=16, index=True
    )  # "emoji" or "tag"
    entity_id: int = Field(index=True)  # ID of the emoji or tag

    action: str = Field(
        sa_type=String(32), max_length=32
    )  # "created", "transferred", "admin_transferred", "admin_edited", "admin_deleted"

    # Previous owner (null for creation)
    from_user_id: Optional[int] = Field(default=None, foreign_key="user.id")
    from_group_id: Optional[int] = Field(default=None, foreign_key="group.id")

    # New owner
    to_user_id: Optional[int] = Field(default=None, foreign_key="user.id")
    to_group_id: Optional[int] = Field(default=None, foreign_key="group.id")

    # Who performed the action
    performed_by_user_id: int = Field(foreign_key="user.id")

    note: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class Reaction(SystemObject, table=True):
    """
    A reaction (like) on a post.

    Users can react with different emojis. The standard "like" is the heart emoji.
    """

    __table_args__ = (
        UniqueConstraint(
            "user_id", "post_id", "emoji_id", name="uix_reaction_user_post_emoji"
        ),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    post_id: int = Field(foreign_key="post.id", index=True)
    emoji_id: int = Field(foreign_key="emoji.id", index=True)

    deleted: bool = Field(default=False)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class PostTip(SystemObject, table=True):
    """A scrip tip sent to a post's author (POST_TYPES feature)."""

    __table_args__ = (
        UniqueConstraint("user_id", "post_id", name="uix_post_tip_user_post"),
    )

    user_id: int = Field(foreign_key="user.id", index=True)  # The tipper
    post_id: int = Field(foreign_key="post.id", index=True)  # The tipped post
    amount: Decimal = Field(  # Gross tip amount in scrip
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    fee_amount: Decimal = Field(  # Platform fee deducted
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    net_amount: Decimal = Field(  # Amount actually received by author
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class PostUnlock(SystemObject, table=True):
    """Records that a user has paid to unlock a post (POST_TYPES feature)."""

    __table_args__ = (
        UniqueConstraint("user_id", "post_id", name="uix_post_unlock_user_post"),
    )

    user_id: int = Field(foreign_key="user.id", index=True)  # The buyer
    post_id: int = Field(foreign_key="post.id", index=True)  # The locked post
    amount_paid: Decimal = Field(  # Gross price at time of purchase
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    fee_amount: Decimal = Field(  # Platform fee deducted
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    net_amount: Decimal = Field(  # Amount actually received by author
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class PostPromotion(SystemObject, table=True):
    """A paid promotion for a post (POST_TYPES feature)."""

    post_id: int = Field(foreign_key="post.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)  # Promoter (usually author)
    amount_paid: Decimal = Field(  # Scrip spent on promotion
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    promotion_tier: str = Field(
        sa_type=String(16), max_length=16
    )  # "basic", "standard", "premium"
    started_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )
    impressions: int = Field(default=0)
    clicks: int = Field(default=0)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class MonetizationPayout(SystemObject, table=True):
    """Records a revenue share payout to a monetized account (POST_TYPES feature)."""

    user_id: int = Field(foreign_key="user.id", index=True)  # The recipient
    amount: Decimal = Field(  # Scrip paid out
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    engagement_score: Decimal = Field(  # User's score at time of payout
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    window_revenue: Decimal = Field(  # Total treasury revenue during this cycle
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    pool_total: Decimal = Field(  # Pool distributed (window_revenue × share %)
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    share_percent: Decimal = Field(  # This user's share of the pool (for audit)
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    cycle_start: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )
    cycle_end: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class MonetizationEvent(SystemObject, table=True):
    """Audit log for monetization status changes (POST_TYPES feature)."""

    user_id: int = Field(foreign_key="user.id", index=True)  # Affected account
    action: str = Field(sa_type=String(16), max_length=16)  # "monetized", "demonetized"
    set_by_user_id: int = Field(foreign_key="user.id")  # Who made the change
    reason: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class Tag(SystemObject, table=True):
    """
    A hashtag definition.

    Tags are created when first used in a post. The first user to create
    a hashtag becomes its owner and can set a description and pinned post.
    Ownership can be transferred to another user or to a group (shared ownership).
    """

    name: str = Field(
        sa_type=String(128), max_length=128, unique=True, index=True
    )  # Without # prefix
    slug: str = Field(
        sa_type=String(128), max_length=128, unique=True, index=True
    )  # URL-safe version
    description: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    created_by_user_id: int = Field(foreign_key="user.id")

    # Ownership - first user to create the hashtag owns it
    # Can transfer to another user or to a group for shared ownership
    owner_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )
    owner_group_id: Optional[int] = Field(
        default=None, foreign_key="group.id", index=True
    )

    # Pinned post - shown at top of hashtag feed, set by owner
    pinned_post_id: Optional[int] = Field(default=None, foreign_key="post.id")

    # Denormalized count
    post_count: int = Field(default=0)

    # Timestamps
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    last_used_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class PostTag(SystemObject, table=True):
    """
    Association between posts and hashtags.
    """

    __table_args__ = (UniqueConstraint("post_id", "tag_id", name="uix_post_tag"),)

    post_id: int = Field(foreign_key="post.id", index=True)
    tag_id: int = Field(foreign_key="tag.id", index=True)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class Mention(SystemObject, table=True):
    """
    A @mention of a user in a post.
    """

    __table_args__ = (UniqueConstraint("post_id", "user_id", name="uix_post_mention"),)

    post_id: int = Field(foreign_key="post.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)  # Mentioned user

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class Follow(SystemObject, table=True):
    """
    User follow relationship.
    """

    __table_args__ = (
        UniqueConstraint("follower_id", "following_id", name="uix_follow"),
    )

    follower_id: int = Field(
        foreign_key="user.id", index=True
    )  # User doing the following
    following_id: int = Field(foreign_key="user.id", index=True)  # User being followed

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class PostView(SystemObject, table=True):
    """
    Tracks individual post views for analytics.
    """

    post_id: int = Field(foreign_key="post.id", index=True)
    viewer_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id"
    )  # None for anonymous

    # Client tracking
    referrer: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    user_agent: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    remote_addr: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )

    viewed_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )


class Conversation(SystemObject, table=True):
    """
    A direct message conversation between users.

    Can be 1:1 or group conversations.
    """

    name: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )  # For group DMs
    is_group: bool = Field(default=False)

    # For 1:1 conversations, store both participants for easy querying
    participant_1_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )
    participant_2_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )

    # Creator (for group conversations)
    creator_id: int = Field(foreign_key="user.id")

    # Group chat management (POST_TYPES feature)
    max_participants: int = Field(default=50)

    # Disappearing messages (POST_TYPES feature) — default TTL in seconds for
    # new messages in this conversation (null = permanent).
    default_message_ttl: Optional[int] = Field(default=None)

    # End-to-end encryption (see docs/roadmap/E2EE.md). Once set, new messages
    # are stored as EncryptedMessage rows (opaque ciphertext) rather than
    # plaintext DirectMessage rows, and legacy plaintext history is hidden.
    is_encrypted: bool = Field(default=False, index=True)

    # When a participant marked the conversation as reaching a Direct Connect
    # hub (POST .../bridged; txwtf.core.dm_bridge): set once, never cleared.
    # A bridged conversation can't be end-to-end encrypted, since the hub's
    # users read it in plaintext (docs/ENCRYPTED_MESSAGING.md, "Bridged
    # conversations"). One with an active hub guest is bridged without it.
    bridged_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Last activity for sorting
    last_message_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class ConversationParticipant(SystemObject, table=True):
    """
    Participant in a conversation.
    """

    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "user_id", name="uix_conversation_participant"
        ),
    )

    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)

    # Group chat roles (POST_TYPES feature): "owner", "admin", "member"
    role: str = Field(default="member", sa_type=String(16), max_length=16)
    invited_by_id: Optional[int] = Field(default=None, foreign_key="user.id")

    # Read status
    last_read_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    unread_count: int = Field(default=0)

    # Settings
    muted: bool = Field(default=False)
    left_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )  # For group DMs - user left

    joined_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class DirectMessage(SystemObject, table=True):
    """
    A direct message in a conversation.
    """

    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    sender_id: int = Field(foreign_key="user.id", index=True)

    content: str = Field(sa_type=String(4096), max_length=4096)
    content_html: Optional[str] = Field(default=None, sa_type=Text())

    # Paid/locked messages (POST_TYPES feature)
    is_paid_content: bool = Field(default=False, index=True)
    price_scrip: Optional[Decimal] = Field(
        default=None, sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    unlock_count: int = Field(default=0)
    revenue_scrip: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    # Disappearing messages (POST_TYPES feature)
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )
    is_ephemeral: bool = Field(default=False, index=True)

    # DM reactions (POST_TYPES feature) — denormalized reaction count
    reaction_count: int = Field(default=0)

    # Soft delete
    deleted: bool = Field(default=False)
    deleted_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class DMUnlock(SystemObject, table=True):
    """Records that a user has paid to unlock a DM (POST_TYPES feature)."""

    __table_args__ = (
        UniqueConstraint("user_id", "direct_message_id", name="uix_dm_unlock_user_msg"),
    )

    user_id: int = Field(foreign_key="user.id", index=True)  # The payer
    direct_message_id: int = Field(foreign_key="directmessage.id", index=True)
    amount_paid: Decimal = Field(  # Gross price at time of purchase
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    fee_amount: Decimal = Field(  # Platform fee deducted
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    net_amount: Decimal = Field(  # Amount actually received by sender
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class CallPolicy(SQLModel, table=True):
    """One user's rules for who may ring or DM them (CALLS_AND_GUESTS.md §4).

    A row exists only once the user sets something; no row means every
    default. A country list doesn't fit in a UserPreference, hence a table.
    """

    __tablename__ = "call_policy"

    user_id: int = Field(primary_key=True, foreign_key="user.id")
    # Who may ring me: everyone, accounts, contacts (mutual follows and anyone
    # I share a conversation with). "from" is an SQL keyword, hence the name.
    ring_from: str = Field(default="everyone", sa_type=String(16), max_length=16)
    # Whether guests may ring me: allow, block.
    anonymous: str = Field(default="allow", sa_type=String(8), max_length=8)
    # Callers by country: off, deny (the listed), allow (only the listed).
    countries_mode: str = Field(default="off", sa_type=String(8), max_length=8)
    # ISO 3166-1 alpha-2 codes, comma-separated; at most 250.
    countries: str = Field(default="", sa_type=Text())
    # Who sees that I'm in a call: mutuals, or nobody and my status shows busy.
    in_call: str = Field(default="mutuals", sa_type=String(8), max_length=8)
    # Whether guests may start a DM with me: allow, block.
    dms_guests: str = Field(default="allow", sa_type=String(8), max_length=8)
    updated_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class CallState(str, PyEnum):
    """A call's state (docs/roadmap/CALLS_AND_GUESTS.md, C1c)."""

    RINGING = "ringing"  # nobody but the caller has accepted yet
    ACTIVE = "active"  # someone else accepted
    ENDED = "ended"


class CallMemberState(str, PyEnum):
    """One member's part in a call."""

    RINGING = "ringing"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    MISSED = "missed"  # not answered within calls.ring_seconds
    LEFT = "left"
    BUSY = "busy"  # already in another live call; not rung
    REFUSED = "refused"  # the call check refused them; not rung


class Call(SQLModel, table=True):
    """A call in a conversation (C1c). The media goes through the relay and
    is end-to-end encrypted; this row is only who rang whom, and when."""

    __tablename__ = "call"
    # One live call per conversation: two members starting one at the same
    # moment get the same call. A partial index, so PostgreSQL and SQLite
    # only; MySQL has none (start_call's look-up still covers it there).
    __table_args__ = (
        Index(
            "uix_call_live_conversation",
            "conversation_id",
            unique=True,
            postgresql_where=sa_text("state <> 'ended'"),
            sqlite_where=sa_text("state <> 'ended'"),
        ).ddl_if(dialect=("postgresql", "sqlite")),
    )

    # 22 URL-safe random characters: the token's ``call`` claim.
    id: str = Field(primary_key=True, sa_type=String(22), max_length=22)
    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    creator_id: int = Field(foreign_key="user.id", index=True)
    video: bool = Field(default=False)
    state: str = Field(
        default=CallState.RINGING.value, sa_type=String(16), max_length=16, index=True
    )
    # hangup, no_answer, declined or failed, once ended.
    end_reason: Optional[str] = Field(default=None, sa_type=String(16), max_length=16)
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )
    answered_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    ended_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class CallMember(SQLModel, table=True):
    """A member of a call: rung, or the caller."""

    __tablename__ = "call_member"
    __table_args__ = (UniqueConstraint("call_id", "user_id", name="uix_call_member"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    call_id: str = Field(foreign_key="call.id", index=True, sa_type=String(22))
    user_id: int = Field(foreign_key="user.id", index=True)
    state: str = Field(
        default=CallMemberState.RINGING.value,
        sa_type=String(16),
        max_length=16,
        index=True,
    )
    # The AuthorizedSession that accepted, for answered_elsewhere and /token.
    session_uuid: Optional[str] = Field(default=None, sa_type=String(48), max_length=48)
    rung_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    joined_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    left_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class DMReaction(SystemObject, table=True):
    """An emoji reaction on a DM message (POST_TYPES feature)."""

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "direct_message_id",
            "emoji_id",
            name="uix_dm_reaction_user_msg_emoji",
        ),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    direct_message_id: int = Field(foreign_key="directmessage.id", index=True)
    emoji_id: int = Field(foreign_key="emoji.id", index=True)

    deleted: bool = Field(default=False)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class UserFile(SystemObject, table=True):
    """
    User-uploaded file with backend-agnostic metadata.

    Files can be stored on various backends (filesystem, S3, SFTP, etc.)
    and this model stores metadata regardless of storage location.

    Sharing modes:
    - is_global: True means this file is available to all users (admin-only to set)
    - shared_with_group_id: If set, file is available to all members of that group
    """

    user_id: int = Field(foreign_key="user.id", index=True)

    # Original file info
    original_name: str = Field(sa_type=String(256), max_length=256)
    mime_type: str = Field(sa_type=String(128), max_length=128)
    # Use 64-bit BIGINT — individual user uploads can exceed 2 GB
    # (the 32-bit int limit) once cloud-drive style features are
    # enabled (mailbox exports, video, archive bundles).
    file_size: int = Field(default=0, sa_type=BigInteger)

    # Storage backend info
    storage_backend: StorageBackendType = Field(default=StorageBackendType.FILESYSTEM)
    # Backend-specific key/path. Indexed (as is the preview key) because the
    # /uploads mount looks up the file behind every request path.
    storage_key: str = Field(sa_type=String(512), max_length=512, index=True)

    # Optional preview/thumbnail
    preview_storage_key: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512, index=True
    )

    # Checksums for integrity
    checksum_sha256: str = Field(sa_type=String(64), max_length=64)

    # URL caching (for performance with signed URLs)
    cached_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    cached_url_expires: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    # Metadata
    description: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    alt_text: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )  # Accessibility

    # Privacy - if true, file won't appear in public media grids
    is_private: bool = Field(default=False, index=True)

    # Global sharing - file is available to all users (only super admins can set)
    is_global: bool = Field(default=False, index=True)

    # Group sharing - file is available to all members of this group (group admins can set)
    shared_with_group_id: Optional[int] = Field(
        default=None, foreign_key="group.id", index=True
    )

    # Soft delete
    deleted: bool = Field(default=False)
    view_count: int = Field(default=0)

    # End-to-end encryption (Phase E5 — media in transit).
    # When True the stored bytes are an opaque client-produced ciphertext:
    # the server never holds the key and must not downsample, preview,
    # transcode or otherwise inspect the content. The real content-type and
    # filename live inside the E2EE message payload; the wrapped file key is
    # delivered client-to-client. ``encryption_algorithm`` / ``encryption_nonce``
    # are non-secret opaque metadata a client needs (together with the key it
    # receives over E2EE) to decrypt.
    is_encrypted: bool = Field(default=False, index=True)
    encryption_algorithm: Optional[str] = Field(
        default=None, sa_type=String(32), max_length=32
    )
    encryption_nonce: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64
    )

    # Encrypted media store (see docs/roadmap/ENCRYPTED_MEDIA_STORE.md).
    # The current version of the content-encryption key (CEK) the ciphertext is
    # sealed under. Bumped every time the owner rotates the CEK (e.g. after
    # revoking a viewer); ``MediaKeyGrant`` rows carry the matching version so a
    # revoked viewer's stale wrap cannot open a newer version. 0 for the legacy
    # single-recipient DM-attachment path that predates the grant table.
    cek_version: int = Field(default=0)

    # Durable blob backend (bot memory / general blob storage). These make an
    # otherwise-opaque upload organizable and discoverable by its owner without
    # touching the existing web-media flows:
    #   * ``purpose`` — a coarse, indexed organizational category chosen by the
    #     owner (e.g. "memory_snapshot", "embedding_pack", "backup").
    #   * ``blob_metadata`` — an open JSON key/value bag (stored as text) for
    #     arbitrary owner-defined attributes. Fine-grained tags live in the
    #     normalized ``UserFileTag`` table so they can be filtered efficiently.
    # The remaining structured metadata the durable store guarantees is already
    # modeled: owner (``user_id``), content-type (``mime_type``), created
    # (``created_at``) and updated (``updated_at``) timestamps.
    purpose: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128, index=True
    )
    blob_metadata: Optional[str] = Field(default=None, sa_type=Text)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    # Bumped whenever the blob's bytes or metadata are updated in place, so a
    # durable artifact (e.g. a bot's memory snapshot) keeps a stable id/url while
    # exposing when it last changed.
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class UserFileTag(SystemObject, table=True):
    """A single free-form tag attached to a :class:`UserFile`.

    Tags are normalized (trimmed, lower-cased, de-duplicated) by the blob-store
    helpers before they land here so filtering is predictable and portable
    across SQLite/Postgres/MySQL without relying on DB-specific JSON operators.
    ``owner_user_id`` is denormalized from the file's owner so an owner-scoped
    "find my blobs tagged X" search is a single indexed lookup.
    """

    __table_args__ = (UniqueConstraint("user_file_id", "tag", name="uix_userfile_tag"),)

    user_file_id: int = Field(foreign_key="userfile.id", index=True)
    owner_user_id: int = Field(foreign_key="user.id", index=True)
    tag: str = Field(sa_type=String(128), max_length=128, index=True)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class MediaKeyGrant(SystemObject, table=True):
    """A per-recipient wrapped content-encryption key for an encrypted media
    object (envelope encryption; see docs/roadmap/ENCRYPTED_MEDIA_STORE.md).

    Authorizing a viewer to decrypt an encrypted ``UserFile`` means creating one
    of these rows: the owner seals the file's CEK to the grantee's published
    public key material and stores the opaque result in ``wrapped_cek``. The
    server holds only the sealed blob and can never recover the CEK or the
    plaintext. Revoking a viewer deletes their grant and the owner rotates the
    CEK (new ``cek_version``), re-wrapping for the remaining grantees.
    """

    __table_args__ = (
        UniqueConstraint(
            "media_object_id",
            "cek_version",
            "grantee",
            name="uix_media_key_grant",
        ),
    )

    media_object_id: int = Field(foreign_key="userfile.id", index=True)
    cek_version: int = Field(default=1, index=True)

    # Local ``user:<id>`` or a federated actor ``@user@domain``.
    grantee: str = Field(sa_type=String(320), max_length=320, index=True)
    # Home domain of the grantee for a federated grant (NULL for local).
    grantee_domain: Optional[str] = Field(
        default=None, sa_type=String(255), max_length=255, index=True
    )
    # Which recipient public key the CEK was sealed to, so a recipient key
    # rotation is detectable (the grant is then stale and must be re-issued).
    grantee_identity_key_id: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128
    )

    # Opaque sealed CEK (base64). Server never opens it.
    wrapped_cek: str = Field(sa_type=Text)
    wrap_algorithm: str = Field(
        default="crypto_box_seal", sa_type=String(32), max_length=32
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    created_by: Optional[int] = Field(default=None, foreign_key="user.id")


class PostAttachment(SystemObject, table=True):
    """
    Association between posts and file attachments.
    """

    __table_args__ = (
        UniqueConstraint("post_id", "user_file_id", name="uix_post_attachment"),
    )

    post_id: int = Field(foreign_key="post.id", index=True)
    user_file_id: int = Field(foreign_key="userfile.id", index=True)
    display_order: int = Field(default=0)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class DMAttachment(SystemObject, table=True):
    """
    Association between direct messages and file attachments.
    """

    __table_args__ = (
        UniqueConstraint("direct_message_id", "user_file_id", name="uix_dm_attachment"),
    )

    direct_message_id: int = Field(foreign_key="directmessage.id", index=True)
    user_file_id: int = Field(foreign_key="userfile.id", index=True)
    display_order: int = Field(default=0)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class UserBlock(SystemObject, table=True):
    """
    Represents a user blocking another user.

    When user A blocks user B:
    - A will not see B's posts in top-level feeds
    - B's posts in reply threads will show a "blocked" placeholder for A
    - B cannot start a conversation with A, or send in a 1:1 conversation
      they share (txwtf.core.social.may_start_conversation)
    """

    __table_args__ = (
        UniqueConstraint("blocker_id", "blocked_id", name="uix_user_block"),
    )

    blocker_id: int = Field(
        foreign_key="user.id", index=True
    )  # User who initiated the block
    blocked_id: int = Field(foreign_key="user.id", index=True)  # User who is blocked

    # Optional reason for the block (for user's own reference)
    reason: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


# =============================================================================
# URL Shortening / Link Preview Models
# =============================================================================


class ShortenedUrl(SystemObject, table=True):
    """
    A shortened URL for link tracking.

    Each link shared in posts gets a shortened URL that redirects through
    the system, allowing click tracking and analytics.
    """

    __tablename__ = "shortenedurl"

    # Short code for the URL (e.g., "abc123")
    short_code: str = Field(sa_type=String(16), max_length=16, unique=True, index=True)

    # Original destination URL
    original_url: str = Field(sa_type=String(4096), max_length=4096)

    # Domain of original URL (for filtering/analytics)
    domain: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256, index=True
    )

    # User who created the link (optional for anonymous links)
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)

    # Post this link was first shared in (optional)
    post_id: Optional[int] = Field(default=None, foreign_key="post.id", index=True)

    # OpenGraph/Twitter Card metadata
    og_title: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    og_description: Optional[str] = Field(
        default=None, sa_type=String(2048), max_length=2048
    )
    og_image_url: Optional[str] = Field(
        default=None, sa_type=String(2048), max_length=2048
    )
    og_site_name: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    og_type: Optional[str] = Field(default=None, sa_type=String(64), max_length=64)

    # Metadata fetch status
    metadata_fetched: bool = Field(default=False)
    metadata_fetch_error: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    metadata_fetched_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    # Click statistics
    click_count: int = Field(default=0)

    # Whether the link is enabled (can be disabled for spam/abuse)
    enabled: bool = Field(default=True)

    # Timestamps
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    last_clicked_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class LinkClick(SystemObject, table=True):
    """
    Record of a click on a shortened URL.

    Tracks individual clicks for detailed analytics including
    referrer, user agent, and geographic information.
    """

    __tablename__ = "linkclick"

    # Link that was clicked
    shortened_url_id: int = Field(foreign_key="shortenedurl.id", index=True)

    # User who clicked (if logged in)
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)

    # Request metadata
    referrer: Optional[str] = Field(default=None, sa_type=String(2048), max_length=2048)
    user_agent: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    remote_addr: Optional[str] = Field(default=None, sa_type=String(64), max_length=64)

    # Geographic info from IP
    country_code: Optional[str] = Field(default=None, sa_type=String(2), max_length=2)

    # Timestamp
    clicked_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class PostLink(SystemObject, table=True):
    """
    Association between posts and shortened URLs.

    A post can contain multiple links, and a link can appear in multiple posts.
    """

    __tablename__ = "postlink"
    __table_args__ = (
        UniqueConstraint("post_id", "shortened_url_id", name="uix_post_link"),
    )

    post_id: int = Field(foreign_key="post.id", index=True)
    shortened_url_id: int = Field(foreign_key="shortenedurl.id", index=True)

    # Position of link in the post content (for ordering)
    position: int = Field(default=0)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


#
# Mail-in-a-Box backed mailbox / alias models (Item 1 of MIAB_WEBMAIL_PLAN)
#


class MailboxStatus(str, PyEnum):
    """Lifecycle status of an EmailAddress row."""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    PENDING = "pending"
    DELETED = "deleted"


class EmailAddressType(str, PyEnum):
    """Kind of email address represented by an EmailAddress row."""

    PRIMARY = "primary"  # Primary mailbox owned by a user
    ADDITIONAL = "additional"  # Additional real mailbox owned by a user
    ALIAS = "alias"  # Alias forwarding to one or more targets
    SHARED = "shared"  # Group-owned (e.g., support@)
    SYSTEM = "system"  # noreply@, postmaster@, etc.


class EmailAddress(SystemObject, table=True):
    """
    A mailbox or alias provisioned via Mail-in-a-Box and associated with
    a txwtf user, group, or system.

    For real mailboxes the encrypted MiaB credential is stored in
    ``miab_password_enc`` (Fernet ciphertext, prefixed with a key id).
    Aliases leave that null and populate ``forward_targets`` instead.
    """

    __tablename__ = "emailaddress"

    email: str = Field(
        sa_type=String(320),
        max_length=320,
        unique=True,
        index=True,
    )
    domain: str = Field(
        sa_type=String(253),
        max_length=253,
        index=True,
    )
    address_type: EmailAddressType = Field(default=EmailAddressType.ADDITIONAL)

    owner_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )
    owner_group_id: Optional[int] = Field(
        default=None, foreign_key="group.id", index=True
    )
    owner_type: str = Field(
        default="user",
        sa_type=String(16),
        max_length=16,
    )  # "user" | "group" | "system"

    quota_mb: int = Field(default=1024)
    quota_used_bytes: int = Field(
        default=0, sa_column=Column(BigInteger, nullable=False, server_default="0")
    )
    status: MailboxStatus = Field(default=MailboxStatus.PENDING)

    # Encrypted SMTP/IMAP credential. Stored as "v1:<base64-fernet-ciphertext>".
    # NULL for aliases.
    miab_password_enc: Optional[str] = Field(
        default=None,
        sa_type=String(2048),
        max_length=2048,
    )
    miab_synced: bool = Field(default=False)
    miab_last_sync: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    miab_sync_error: Optional[str] = Field(
        default=None,
        sa_type=String(1024),
        max_length=1024,
    )

    # Comma-separated forwarding targets for ALIAS rows.
    forward_targets: Optional[str] = Field(
        default=None,
        sa_type=String(2048),
        max_length=2048,
    )

    # Self-referential FK: ALIAS rows may point to their "parent"
    # mailbox (the EmailAddress row whose address is one of the
    # forwarding targets). When the parent is transferred or sold,
    # all aliases with this FK set follow ownership. See
    # ``_transfer_mailbox_ownership`` and the user-facing alias
    # creation endpoint.
    parent_address_id: Optional[int] = Field(
        default=None,
        foreign_key="emailaddress.id",
        index=True,
    )

    created_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: Optional[datetime] = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )


class MailUserSession(SQLModel, table=True):
    """
    Cached per-session decrypted credentials so the IMAP/SMTP pool can
    open connections without round-tripping to the master key on every
    request. Rows are deleted on logout and on TTL expiry.
    """

    __tablename__ = "mailusersession"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    address_id: int = Field(foreign_key="emailaddress.id", index=True)
    session_token: str = Field(
        sa_type=String(128),
        max_length=128,
        unique=True,
        index=True,
    )
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_at: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class MailboxFolderState(SQLModel, table=True):
    """Per-mailbox per-folder watermark used by the new-mail poller.

    Tracks the highest IMAP UID we have already emitted a notification
    for. New messages with UID > ``last_seen_uid`` produce a
    ``MAILBOX_MESSAGE_RECEIVED`` notification on the next poll.
    """

    __tablename__ = "mailboxfolderstate"
    __table_args__ = (
        UniqueConstraint(
            "email_address_id", "folder", name="uix_mailboxfolderstate_addr_folder"
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    email_address_id: int = Field(foreign_key="emailaddress.id", index=True)
    folder: str = Field(sa_type=String(255), max_length=255)
    last_seen_uid: int = Field(
        default=0, sa_column=Column(BigInteger(), nullable=False, default=0)
    )
    updated_at: Optional[datetime] = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )


# =============================================================================
# Item 7 — Square payments → scrip → quota contracts
# =============================================================================


class SKUKind(str, PyEnum):
    """Kind of billing SKU.

    SCRIP_PACK is a USD-priced top-up that mints scrip into the user's
    bank account. QUOTA_* SKUs are not bought one-shot — they are the
    template for a daily-debit `QuotaContract` against the user's scrip
    balance.
    """

    SCRIP_PACK = "scrip_pack"
    QUOTA_MAILBOX = "quota_mailbox"
    QUOTA_ALIAS = "quota_alias"
    QUOTA_UPGRADE = "quota_upgrade"
    QUOTA_USER_ATTACHMENT = "quota_attachment"
    """Per-user attachment storage. Charges a base ``daily_scrip_cost``
    plus a metered overage above an included GB allowance carried in the
    contract's ``params_json``."""


class OrderStatus(str, PyEnum):
    DRAFT = "draft"
    PENDING_PAYMENT = "pending_payment"
    PAID = "paid"  # Square payment cleared
    CREDITED = "credited"  # scrip minted into user's account
    FAILED = "failed"
    REFUNDED = "refunded"
    CANCELLED = "cancelled"


class ContractStatus(str, PyEnum):
    ACTIVE = "active"
    LAPSED = "lapsed"
    SUSPENDED = "suspended"
    CANCELLED = "cancelled"


class BillingSKU(SystemObject, table=True):
    """
    Catalog row. SCRIP_PACK rows have a USD price (price_cents) and a
    scrip_amount; QUOTA_* rows have a daily_scrip_cost (and NULL
    price_cents).
    """

    __tablename__ = "billing_sku"

    code: str = Field(
        sa_column=Column(String(64), unique=True, index=True, nullable=False)
    )
    kind: SKUKind = Field(index=True)
    name: str = Field(sa_type=String(255), max_length=255)
    description: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    price_cents: Optional[int] = Field(default=None)
    currency: str = Field(default="USD", sa_type=String(8), max_length=8)
    daily_scrip_cost: Optional[Decimal] = Field(
        default=None,
        sa_column=Column(DECIMAL(precision=20, scale=4), nullable=True),
    )
    scrip_amount: Optional[Decimal] = Field(
        default=None,
        sa_column=Column(DECIMAL(precision=20, scale=4), nullable=True),
    )
    config_json: str = Field(default="{}", sa_type=Text)
    enabled: bool = Field(default=True, index=True)
    # Square catalog mapping. ``square_catalog_object_id`` is the
    # CatalogItem id (parent), ``square_variation_id`` is the variation
    # id used when creating Square payments / orders. Null means the
    # SKU is local-only and has not been published to Square.
    square_catalog_object_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String(64), nullable=True, index=True),
    )
    square_variation_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String(64), nullable=True),
    )
    square_synced_time: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        )
    )


class BillingOrder(SystemObject, table=True):
    """A Square scrip-pack purchase order.

    QUOTA_* SKUs are not bought through this table — they go through
    QuotaContract.  Status FSM:
      DRAFT -> PENDING_PAYMENT -> PAID -> CREDITED  (happy path)
      PENDING_PAYMENT -> FAILED                     (Square decline)
      CREDITED -> REFUNDED
    """

    __tablename__ = "billing_order"

    user_id: int = Field(foreign_key="user.id", index=True)
    sku_id: int = Field(foreign_key="billing_sku.id")
    sku_code: str = Field(sa_type=String(64), max_length=64)
    sku_kind: SKUKind
    price_cents: int
    currency: str = Field(default="USD", sa_type=String(8), max_length=8)
    scrip_amount: Decimal = Field(
        default=Decimal("0"),
        sa_column=Column(DECIMAL(precision=20, scale=4)),
    )
    status: OrderStatus = Field(default=OrderStatus.DRAFT, index=True)
    idempotency_key: str = Field(
        sa_column=Column(String(64), unique=True, index=True, nullable=False),
    )
    square_order_id: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128
    )
    fulfillment_error: Optional[str] = Field(
        default=None, sa_type=String(2048), max_length=2048
    )
    credited_ledger_entry_id: Optional[int] = Field(
        default=None, foreign_key="ledgerentry.id"
    )
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    paid_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    credited_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class BillingPayment(SystemObject, table=True):
    """One Square Payment row (audit). One per BillingOrder in v1."""

    __tablename__ = "billing_payment"

    order_id: int = Field(foreign_key="billing_order.id", index=True)
    square_payment_id: str = Field(
        sa_column=Column(String(128), unique=True, index=True, nullable=False),
    )
    amount_cents: int
    currency: str = Field(sa_type=String(8), max_length=8)
    status: str = Field(sa_type=String(32), max_length=32)
    receipt_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    raw_json: str = Field(sa_type=Text, default="")
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class BillingRefund(SystemObject, table=True):
    __tablename__ = "billing_refund"

    payment_id: int = Field(foreign_key="billing_payment.id", index=True)
    square_refund_id: str = Field(
        sa_column=Column(String(128), unique=True, index=True, nullable=False),
    )
    amount_cents: int
    reason: Optional[str] = Field(default=None, sa_type=String(255), max_length=255)
    status: str = Field(sa_type=String(32), max_length=32)
    raw_json: str = Field(sa_type=Text, default="")
    scrip_clawed_back: Decimal = Field(
        default=Decimal("0"),
        sa_column=Column(DECIMAL(precision=20, scale=4)),
    )
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class QuotaContract(SystemObject, table=True):
    """A daily-debit subscription that pays for one provisioned mailbox /
    alias / quota upgrade out of a user's scrip balance."""

    __tablename__ = "quota_contract"

    user_id: int = Field(foreign_key="user.id", index=True)
    sku_id: int = Field(foreign_key="billing_sku.id")
    sku_code: str = Field(sa_type=String(64), max_length=64)
    sku_kind: SKUKind
    daily_scrip_cost: Decimal = Field(
        sa_column=Column(DECIMAL(precision=20, scale=4)),
    )
    email_address_id: Optional[int] = Field(
        default=None, foreign_key="emailaddress.id", index=True
    )
    params_json: str = Field(default="{}", sa_type=Text)
    status: ContractStatus = Field(default=ContractStatus.ACTIVE, index=True)
    started_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    last_charged_date: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )
    lapsed_since: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    cancelled_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    suspended_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class QuotaContractCharge(SystemObject, table=True):
    """Per-day audit row for the daily-charge job. The
    (contract_id, charge_date) unique constraint enforces one charge per
    contract per day."""

    __tablename__ = "quota_contract_charge"

    contract_id: int = Field(foreign_key="quota_contract.id", index=True)
    # Stored as midnight-UTC datetime so it's portable across SQLite/Postgres.
    charge_date: datetime = Field(
        sa_column=Column(DateTime(timezone=True), index=True, nullable=False),
    )
    scrip_cost: Decimal = Field(
        sa_column=Column(DECIMAL(precision=20, scale=4)),
    )
    success: bool = Field(default=False)
    ledger_entry_id: Optional[int] = Field(default=None, foreign_key="ledgerentry.id")
    error: Optional[str] = Field(default=None, sa_type=String(255), max_length=255)
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )

    __table_args__ = (
        UniqueConstraint("contract_id", "charge_date", name="uix_contract_charge_day"),
    )


class ScripWarnState(SystemObject, table=True):
    """Tracks the highest threshold (in days of runway) at which a user
    has been warned about a low scrip balance.  Cleared on top-up so
    subsequent low-balance dips re-trigger from the top of the ladder."""

    __tablename__ = "scrip_warn_state"

    user_id: int = Field(foreign_key="user.id", unique=True, index=True)
    last_warned_threshold: Optional[int] = Field(default=None)
    last_warned_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


# =============================================================================
# Mailbox marketplace — limit-order-style scrip-priced mailbox sales
# =============================================================================


class MailboxListingStatus(str, PyEnum):
    """Lifecycle for a seller-side mailbox listing.

    OPEN     — created, not yet matched.
    CANCELLED— seller withdrew.
    FILLED   — matched against a buyer; ownership transferred.
    EXPIRED  — admin-expired.
    """

    OPEN = "open"
    CANCELLED = "cancelled"
    FILLED = "filled"
    EXPIRED = "expired"


class MailboxBidStatus(str, PyEnum):
    """Lifecycle for a buyer-side mailbox bid (escrowed scrip)."""

    OPEN = "open"
    CANCELLED = "cancelled"
    FILLED = "filled"
    EXPIRED = "expired"


class MailboxListing(SystemObject, table=True):
    """
    Seller-side ASK on one of the seller's existing mailboxes
    (``EmailAddress``). Pricing is in SCRIP and the listing is filled
    by either a direct buy-now or by automatic matching against an
    existing :class:`MailboxBid` for the same domain.
    """

    __tablename__ = "mailbox_listing"

    seller_user_id: int = Field(foreign_key="user.id", index=True)
    email_address_id: int = Field(
        foreign_key="emailaddress.id", index=True, unique=True
    )
    domain: str = Field(sa_type=String(253), max_length=253, index=True)
    ask_scrip: Decimal = Field(
        sa_column=Column(DECIMAL(precision=20, scale=4), nullable=False),
    )
    status: MailboxListingStatus = Field(default=MailboxListingStatus.OPEN, index=True)
    buyer_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )
    fill_price_scrip: Optional[Decimal] = Field(
        default=None,
        sa_column=Column(DECIMAL(precision=20, scale=4), nullable=True),
    )
    matched_bid_id: Optional[int] = Field(default=None, index=True)
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    filled_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    cancelled_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


class MailboxBid(SystemObject, table=True):
    """
    Buyer-side BID. The bidder offers up to ``max_scrip`` SCRIP for any
    mailbox in ``domain`` (or any domain when ``domain`` is NULL).
    SCRIP equal to ``max_scrip`` is moved into the system reserve at
    bid-creation time and either refunded on cancel/expire or paid out
    to the seller (with any difference refunded to the bidder) on
    fill.
    """

    __tablename__ = "mailbox_bid"

    bidder_user_id: int = Field(foreign_key="user.id", index=True)
    domain: Optional[str] = Field(
        default=None,
        sa_type=String(253),
        max_length=253,
        index=True,
    )
    max_scrip: Decimal = Field(
        sa_column=Column(DECIMAL(precision=20, scale=4), nullable=False),
    )
    escrowed_scrip: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=20, scale=4), nullable=False, server_default="0"
        ),
    )
    status: MailboxBidStatus = Field(default=MailboxBidStatus.OPEN, index=True)
    matched_listing_id: Optional[int] = Field(default=None, index=True)
    fill_price_scrip: Optional[Decimal] = Field(
        default=None,
        sa_column=Column(DECIMAL(precision=20, scale=4), nullable=True),
    )
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    filled_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    cancelled_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )


# ---------------------------------------------------------------------------
# Federation (see docs/roadmap/FEDERATION.md)
# ---------------------------------------------------------------------------


class FederatedPeerStatus(str, PyEnum):
    """Lifecycle status of a federated peer domain."""

    PENDING = "pending"  # discovered / requested, not yet approved by an admin
    ACTIVE = "active"  # approved and peering
    SUSPENDED = "suspended"  # temporarily not peering (auto or admin)
    BLOCKED = "blocked"  # permanently rejected by an admin


class FederationPeeringPolicy(str, PyEnum):
    """How this domain exchanges content with a given peer."""

    PUSH_PULL = "push+pull"  # accept pushes and serve/issue pulls
    PULL_ONLY = "pull-only"  # never accept pushes; only fetch on demand
    SUSPENDED = "suspended"  # no exchange while suspended


class FederatedPeer(SystemObject, table=True):
    """A remote TX.WTF domain this instance peers with.

    Each domain maintains *its own* trust graph (PGP/EigenTrust model); there is
    no global authority. ``base_trust`` is admin-set; ``effective_trust`` is
    computed from observed behavior (see ``txwtf/core/trust.py``).
    """

    __tablename__ = "federated_peer"

    domain: str = Field(sa_type=String(253), max_length=253, unique=True, index=True)
    status: FederatedPeerStatus = Field(default=FederatedPeerStatus.PENDING, index=True)
    peering_policy: FederationPeeringPolicy = Field(
        default=FederationPeeringPolicy.PUSH_PULL
    )
    federation_base_url: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    # Current Ed25519 signing public key of the peer (PEM), used to verify
    # inbound signed envelopes.
    public_key: Optional[str] = Field(default=None, sa_type=Text())
    public_key_id: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    # Comma-separated list of categories/tags/currencies we accept from them.
    subscribed_categories: Optional[str] = Field(default=None, sa_type=Text())

    # Trust scores, clamped to [0, 1].
    base_trust: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=5, scale=4), nullable=False, server_default="0.5"
        ),
    )
    effective_trust: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=5, scale=4), nullable=False, server_default="0.5"
        ),
    )

    # Observed behavior signals that drive effective_trust.
    uptime_ratio: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=5, scale=4), nullable=False, server_default="1.0"
        ),
    )
    avg_latency_ms: int = Field(default=0)
    signature_failures: int = Field(default=0)
    abuse_reports: int = Field(default=0)
    rate_violations: int = Field(default=0)

    last_seen_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_rate_violation_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Feed sync state (txwtf/core/fed_feed.py). ``subscribed_at`` is when the
    # peer last accepted our ``POST /federation/subscribe`` (NULL: never, or
    # withdrawn). ``pull_watermark`` is the peer's own anti-entropy watermark,
    # kept verbatim and sent back as ``since`` on the next pull.
    subscribed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    pull_watermark: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64
    )
    last_pulled_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_sync_error: Optional[str] = Field(default=None, sa_type=Text())

    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )


class PeerTrustEdge(SystemObject, table=True):
    """A peer's *stated* trust in one of its own peers.

    Used to compute transitive (peers-of-peers) trust. ``from_domain`` asserts
    ``asserted_trust`` in ``to_domain``; this is advisory input only and is
    always clamped by our own ceilings for indirect peers.
    """

    __tablename__ = "peer_trust_edge"

    from_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    to_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    asserted_trust: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=5, scale=4), nullable=False, server_default="0.0"
        ),
    )
    fetched_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )

    __table_args__ = (
        UniqueConstraint(
            "from_domain", "to_domain", name="uix_peer_trust_edge_from_to"
        ),
    )


#
# Federated authentication -- identity brokering across instances.
# See docs/roadmap/FEDERATED_AUTH.md and txwtf/core/fed_auth.py.
#
# This deployment acts as an OIDC Provider to its relying parties (see
# txwtf/core/oidc_flow.py) AND as an OIDC *client* of peer instances, so a
# person whose account lives on a peer can sign in to a relying party here
# without that relying party ever learning the mesh exists.
#


class FederatedAuthGroupPolicy(str, PyEnum):
    """How a peer's group claims map onto local groups.

    ``IGNORE`` is the default on purpose: a peer's ``root`` group must not make
    anyone an administrator here just because that peer says so. Local group
    membership for a brokered identity is a decision this deployment makes.
    """

    IGNORE = "ignore"  # remote groups grant nothing; default_groups only
    MAP = "map"  # only explicitly mapped remote -> local names are granted
    MIRROR = "mirror"  # remote names applied verbatim (single-operator meshes)


class FederatedAuthProvider(SystemObject, table=True):
    """A peer instance this deployment will delegate authentication to.

    Holds the OIDC client credentials this deployment owns *at* the peer (it is
    the relying party on that leg), the cached discovery document, and the
    policy applied to identities that arrive through it.

    ``client_secret`` is stored recoverable -- unlike ``OIDCClient.client_secret_hash``
    -- because we are the client and must present it at the peer's token
    endpoint. Sealing that class of secret is tracked in the roadmap.
    """

    __tablename__ = "federated_auth_provider"

    # The peer's home domain, e.g. "beta.example". Matches FederatedPeer.domain
    # when the provider was bootstrapped from the peer graph, but a provider may
    # also be configured by hand for an instance we do not otherwise peer with.
    domain: str = Field(sa_type=String(253), max_length=253, unique=True, index=True)
    # Display name for the instance chooser on the login page.
    display_name: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    # The peer's OIDC issuer, e.g. "https://beta.example". Every upstream ID
    # token must carry exactly this `iss`.
    issuer: str = Field(sa_type=String(512), max_length=512)
    # Credentials we hold at the peer.
    client_id: str = Field(sa_type=String(128), max_length=128)
    client_secret: Optional[str] = Field(default=None, sa_type=Text())
    scopes: str = Field(
        default="openid profile email groups",
        sa_type=String(512),
        max_length=512,
    )
    enabled: bool = Field(default=True, index=True)
    # True when the credentials were minted over the signed S2S channel rather
    # than entered by an operator.
    auto_registered: bool = Field(default=False)

    # Cached OpenID Provider metadata + JWKS (JSON text), so a login does not
    # pay two extra round trips and a briefly unreachable peer does not break
    # in-flight logins.
    discovery_json: Optional[str] = Field(default=None, sa_type=Text())
    jwks_json: Optional[str] = Field(default=None, sa_type=Text())
    discovery_fetched_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    jwks_fetched_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Identity policy.
    group_policy: FederatedAuthGroupPolicy = Field(
        default=FederatedAuthGroupPolicy.IGNORE
    )
    # JSON object: {"map": {"remote": "local"}, "deny": ["root"],
    #               "default_groups": ["federated-users"]}
    group_policy_json: Optional[str] = Field(default=None, sa_type=Text())

    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )
    last_login_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class FederatedIdentity(SystemObject, table=True):
    """The link ``(origin_domain, remote_subject) -> local user``.

    Keyed on the *pair*, never on the subject alone: subjects are only unique
    within their issuer, so keying on `remote_subject` would merge unrelated
    people from different instances -- the exact bug this feature exists to fix.

    The link is immutable once made. A peer may only ever assert subjects inside
    its own ``origin_domain``.
    """

    __tablename__ = "federated_identity"

    origin_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    # The `sub` claim as issued by the origin instance. Opaque here.
    remote_subject: str = Field(sa_type=String(255), max_length=255, index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    # Last-seen upstream claims, kept for display and re-sync. Not authoritative.
    remote_username: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    remote_email: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256
    )
    remote_email_verified: bool = Field(default=False)
    # JSON array of the group names the origin last asserted, recorded even when
    # the group policy grants nothing, so an operator can see what was claimed.
    remote_groups_json: Optional[str] = Field(default=None, sa_type=Text())
    # "auto" (provisioned on first login) or "linked" (an existing local
    # account was deliberately linked to this remote identity).
    link_method: str = Field(default="auto", sa_type=String(16), max_length=16)
    enabled: bool = Field(default=True)
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    last_login_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    __table_args__ = (
        UniqueConstraint(
            "origin_domain", "remote_subject", name="uix_federated_identity_origin_sub"
        ),
    )


class FederatedAuthRequest(SystemObject, table=True):
    """One in-flight delegated authentication.

    Created when the browser is sent upstream, consumed exactly once when the
    upstream redirects back. Holds the CSRF ``state``, the ``nonce`` the ID
    token must echo, the PKCE verifier, and enough of the original downstream
    request to resume it afterwards.

    Storing this server-side (rather than in a signed cookie) is what makes the
    callback replay-proof: consumption is a database update, so a captured
    callback URL is useless the second time.
    """

    __tablename__ = "federated_auth_request"

    state: str = Field(sa_type=String(128), max_length=128, unique=True, index=True)
    nonce: str = Field(sa_type=String(128), max_length=128)
    code_verifier: str = Field(sa_type=String(160), max_length=160)
    provider_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    # "oidc" -> resume a downstream /oauth/authorize flow after login;
    # "app"  -> plain sign-in to this deployment's own UI.
    mode: str = Field(default="oidc", sa_type=String(8), max_length=8)
    # JSON of the downstream authorization parameters to resume with (mode
    # "oidc"), or the post-login destination (mode "app").
    flow_params_json: Optional[str] = Field(default=None, sa_type=Text())
    return_to: Optional[str] = Field(
        default=None, sa_type=String(1024), max_length=1024
    )
    consumed: bool = Field(default=False, index=True)
    created_time: Optional[datetime] = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    expires_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )


class FederationRoute(SystemObject, table=True):
    """A BGP-inspired path-vector route to a destination domain (the RIB).

    Federation forms an overlay graph of peered domains. To deliver directed
    payloads (encrypted DMs, value transfers) to a domain we are **not**
    directly connected to, we run a lightweight path-vector protocol modeled on
    BGP: every domain advertises the destinations it can reach — beginning with
    itself — and each advertisement carries an ``as_path`` (the ordered list of
    domains the route traverses). Neighbors prepend themselves and re-advertise.

    Each row is **one candidate route** to ``dest_domain`` through a directly
    connected ``next_hop`` peer. We keep *every* candidate (so a destination is
    multi-homed across independent next hops for failure resistance) and mark
    the currently-selected winner with ``is_best`` using a BGP-style decision
    process (LOCAL_PREF → shortest AS_PATH → lowest next-hop latency →
    deterministic tie-break). ``as_path`` also provides loop control: a route
    whose path already contains our domain is rejected.
    """

    __tablename__ = "federation_route"

    # Destination domain this route reaches.
    dest_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    # Directly-connected peer we forward to for this route (the BGP NEXT_HOP).
    next_hop: str = Field(sa_type=String(253), max_length=253, index=True)
    # Neighbor that advertised this route to us (== next_hop for learned routes).
    learned_from: str = Field(sa_type=String(253), max_length=253)
    # Ordered path vector from next_hop … to dest_domain (JSON list of domains).
    as_path: str = Field(sa_type=Text())
    # Domain that originated the reachability (normally == dest_domain).
    origin_domain: str = Field(sa_type=String(253), max_length=253)
    # len(as_path): the shortest-path metric (BGP AS_PATH length).
    path_length: int = Field(default=1)
    # LOCAL_PREF: the next hop's effective trust, clamped to [0, 1].
    local_pref: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=5, scale=4), nullable=False, server_default="0.5"
        ),
    )
    # True for the currently-selected best route to dest_domain.
    is_best: bool = Field(default=False, index=True)
    # True when the neighbor withdrew the route (kept for history/animation).
    withdrawn: bool = Field(default=False, index=True)
    last_updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )

    __table_args__ = (
        UniqueConstraint(
            "dest_domain", "next_hop", name="uix_federation_route_dest_next"
        ),
    )


class FederatedObject(SystemObject, table=True):
    """A federated object known to this domain.

    Doubles as (a) the **seen-set** for Usenet-style dedup/loop control —
    presence of an ``object_id`` means we have already accepted and applied it,
    so duplicates are dropped — and (b) the **lazy cache index** of remote
    content (Phase 7 builds richer caching on top of this row).

    A domain is authoritative only for the objects it originated
    (``is_local=True``). Remote rows are a read-model/cache and are never
    mutated except by ``Update``/``Delete`` activities from their origin.
    """

    __tablename__ = "federated_object"

    # Globally-unique, immutable Object-ID: "<origin-domain>/<type>/<uuid>".
    object_id: str = Field(sa_type=String(512), max_length=512, unique=True, index=True)
    origin_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    obj_type: str = Field(sa_type=String(64), max_length=64, index=True)
    activity: str = Field(sa_type=String(32), max_length=32)
    actor: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    # Parent/in-reply-to Object-ID for thread reconstruction.
    ref: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512, index=True
    )
    # Content integrity hash ("sha256:...") for dedup + verification.
    digest: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)
    # JSON-encoded audience list.
    audience: Optional[str] = Field(default=None, sa_type=Text())
    # JSON-encoded object body.
    payload: Optional[str] = Field(default=None, sa_type=Text())
    # The full signed envelope as received, kept verbatim so we can re-serve it
    # on pull and relay it onward without re-fabricating it.
    envelope: Optional[str] = Field(default=None, sa_type=Text())
    # True when this domain originated the object (authoritative copy).
    is_local: bool = Field(default=False, index=True)
    # Relay hop count observed when first accepted.
    hops: int = Field(default=0)

    # -- Phase 7 lazy-cache management (remote rows only; local is authoritative
    # and never expires). --------------------------------------------------
    # When the cached copy expires and becomes eligible for refresh-on-access.
    # NULL for local objects (no expiry).
    cache_expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Last time this object was read through the lazy-cache accessor (drives
    # retention / eviction). NULL until first access.
    last_accessed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Number of times this cached object was accessed (popularity for retention).
    access_count: int = Field(default=0)
    # True when the cached copy is being served past expiry because the origin
    # was unreachable (a staleness marker surfaced to consumers).
    is_stale: bool = Field(default=False, index=True)
    # True when a Delete activity from the origin tombstoned this object.
    is_deleted: bool = Field(default=False, index=True)

    # Origin-stamped creation time (from the envelope).
    origin_created_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    received_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    last_relayed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class FederatedSubscription(SystemObject, table=True):
    """A peer's standing request for what content it wants pushed to it.

    A peer calls ``POST /federation/subscribe`` to declare the categories /
    tags / currencies it wishes to receive. When we relay a locally-originated
    or accepted activity, we only forward it to peers whose subscription
    accepts the object's category. An empty/NULL ``categories`` means "all".
    """

    __tablename__ = "federated_subscription"

    peer_domain: str = Field(
        sa_type=String(253), max_length=253, unique=True, index=True
    )
    # Comma-separated category/type filter; NULL or empty means "all".
    categories: Optional[str] = Field(default=None, sa_type=Text())
    active: bool = Field(default=True, index=True)
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )


class FederatedTransferStatus(str, PyEnum):
    """Lifecycle status of a cross-domain value transfer (Phase 9)."""

    PENDING = "pending"  # sender leg escrowed; awaiting recipient credit
    SETTLED = "settled"  # recipient credited and acked with a signed receipt
    RECEIVED = "received"  # recipient side: credited the local user
    FAILED = "failed"  # rejected/failed; sender escrow refunded
    REFUNDED = "refunded"  # sender escrow returned after a failed delivery


class FederatedTransfer(SystemObject, table=True):
    """A cross-domain scrip/currency transfer record (audit + reconciliation).

    Each transfer is two local legs — one on the sender domain (escrow into a
    ``__fed_reserve__`` account) and one on the recipient domain (credit from
    the mirrored reserve) — tied together by a signed ``Transfer`` activity and
    an idempotent ``object_id``. No domain ever writes another's ledger.
    """

    __tablename__ = "federated_transfer"

    # Idempotency key: the Transfer activity's Object-ID. A duplicated Transfer
    # with the same object_id never double-credits.
    object_id: str = Field(sa_type=String(512), max_length=512, unique=True, index=True)
    direction: str = Field(sa_type=String(8), max_length=8, index=True)  # out | in
    status: FederatedTransferStatus = Field(
        default=FederatedTransferStatus.PENDING, index=True
    )
    # Fully-qualified actors, e.g. "@alice@tx.wtf".
    sender: str = Field(sa_type=String(512), max_length=512)
    recipient: str = Field(sa_type=String(512), max_length=512)
    sender_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    recipient_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    # Currency sent by the sender.
    currency: str = Field(sa_type=String(16), max_length=16)
    amount: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=28, scale=10), nullable=False, server_default="0"
        ),
    )
    # Currency actually credited to the recipient (differs when a swap leg ran).
    credited_currency: Optional[str] = Field(
        default=None, sa_type=String(16), max_length=16
    )
    credited_amount: Optional[Decimal] = Field(
        default=None, sa_column=Column(DECIMAL(precision=28, scale=10), nullable=True)
    )
    # Swap rate applied when a currency swap was needed (NULL = no swap).
    swap_rate: Optional[Decimal] = Field(
        default=None, sa_column=Column(DECIMAL(precision=28, scale=10), nullable=True)
    )
    # Optional memo/note carried with the transfer.
    memo: Optional[str] = Field(default=None, sa_type=Text())
    # Signed receipt activity Object-ID acknowledging settlement (NULL until ack).
    receipt_id: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    error: Optional[str] = Field(default=None, sa_type=Text())
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    settled_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class SwapRate(SystemObject, table=True):
    """A published currency-swap rate for a directed currency pair (Phase 9).

    ``to_amount = from_amount * rate`` before the treasury spread/fee. A domain
    publishes the rates it is willing to honor; peers cache them and propagate
    updates as ``swap_rate`` network events.
    """

    __tablename__ = "swap_rate"

    from_currency: str = Field(sa_type=String(16), max_length=16, index=True)
    to_currency: str = Field(sa_type=String(16), max_length=16, index=True)
    rate: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=28, scale=10), nullable=False, server_default="0"
        ),
    )
    # Fractional spread taken to __treasury__ on each swap (e.g. 0.03 = 3%).
    spread: Decimal = Field(
        sa_column=Column(
            DECIMAL(precision=9, scale=6), nullable=False, server_default="0"
        ),
    )
    enabled: bool = Field(default=True, index=True)
    effective_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    modified_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )

    __table_args__ = (
        UniqueConstraint("from_currency", "to_currency", name="uix_swap_rate_from_to"),
    )


class ClusterNode(SystemObject, table=True):
    """A member node of the local cluster (intra-domain scaling / HA).

    Live liveness is tracked in Redis with a TTL heartbeat; this DB row exists
    for observability and history so the admin dashboard can show which nodes
    have been part of the cluster, their version/region, and when each was last
    seen. ``status`` is a coarse derived flag persisted on heartbeat.
    """

    __tablename__ = "cluster_node"

    # Stable per-process identity (get_node_id): honors TXWTF_NODE_ID else
    # "{hostname}-{pid}-{uuid8}".
    node_id: str = Field(sa_type=String(256), max_length=256, unique=True, index=True)
    # Deployment region / availability zone (free-form).
    region: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)
    # Application version / git SHA the node is running.
    version: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)
    # Comma-separated role flags (e.g. "web,worker,leader").
    role_flags: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)
    # Whether this node currently holds the singleton-jobs leader lease.
    is_leader: bool = Field(default=False)
    # Coarse status: "online" | "draining" | "offline".
    status: str = Field(default="online", sa_type=String(32), max_length=32, index=True)
    first_seen: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    last_heartbeat: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class FederationOutbox(SystemObject, table=True):
    """Durable push-delivery queue for locally-originated federated activity.

    When a local action (post, reply, reaction) produces a federatable object,
    one row is enqueued per subscribed relay target holding the signed base
    envelope to deliver. A leader-elected background worker drains the queue: it
    advances + re-signs the envelope per peer and POSTs it to the peer's inbox.
    Failures are retried with exponential backoff until a max attempt cap, at
    which point the row is marked ``failed`` (anti-entropy pull remains the
    backstop). Delivery is idempotent — peers dedup by Object-ID — so a retry
    after an ambiguous outcome is safe.
    """

    __tablename__ = "federation_outbox"
    __table_args__ = (
        UniqueConstraint(
            "object_id", "peer_domain", name="uq_federation_outbox_object_peer"
        ),
    )

    # Object-ID of the locally-originated FederatedObject being delivered.
    object_id: str = Field(sa_type=String(512), max_length=512, index=True)
    # Target peer domain (matches FederatedPeer.domain).
    peer_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    # Object category (post/reply/reaction/...) for observability/filtering.
    obj_type: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64, index=True
    )
    # The signed base envelope (JSON) to relay; advanced + re-signed at delivery.
    envelope: str = Field(sa_type=Text())
    # pending | delivered | failed
    status: str = Field(default="pending", sa_type=String(16), index=True)
    attempts: int = Field(default=0)
    last_error: Optional[str] = Field(default=None, sa_type=Text())
    # Earliest time the row is eligible for (re)delivery.
    next_attempt_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True)
    )
    created_time: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    delivered_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    updated_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )


class UserIdentityKey(SystemObject, table=True):
    """A user's long-term PUBLIC identity keys for end-to-end encryption.

    The server is zero-knowledge: it stores only *public* key material here.
    Private keys never leave the client (see :class:`UserKeyBackup` for the
    passphrase-wrapped recovery blob, which is also opaque to the server).

    Two public keys are published per user:

    * ``identity_key_ed25519`` — Ed25519 public key used to *verify* signatures
      the client makes over its signed prekey (X3DH SPK signature).
    * ``identity_key_x25519`` — X25519 public key used as the Diffie-Hellman
      identity key (IK) in the X3DH handshake.

    ``registration_id`` is a Signal-style random identifier that lets a client
    detect when a peer has reinstalled / rotated its identity (which must reset
    the Double Ratchet session).
    """

    __tablename__ = "user_identity_key"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_identity_key_user"),)

    user_id: int = Field(foreign_key="user.id", index=True)
    # Base64-encoded 32-byte Ed25519 public signing key.
    identity_key_ed25519: str = Field(sa_type=String(128), max_length=128)
    # Base64-encoded 32-byte X25519 public DH key.
    identity_key_x25519: str = Field(sa_type=String(128), max_length=128)
    # Signal-style registration id (detects identity reset).
    registration_id: int = Field(default=0)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class UserSignedPreKey(SystemObject, table=True):
    """A user's current signed prekey (X3DH SPK).

    Public-only. ``signature`` is an Ed25519 signature over ``public_key`` made
    by the user's identity signing key, so any peer can verify the SPK is
    authentic before running X3DH. Rotated periodically by the client; only the
    active row is served in a prekey bundle.
    """

    __tablename__ = "user_signed_prekey"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "device_id",
            "key_id",
            name="uq_user_signed_prekey_user_device_key",
        ),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    # The E2EEDevice.device_id this prekey belongs to; 1 is the legacy identity.
    device_id: int = Field(
        default=1, sa_column=Column(Integer(), nullable=False, server_default="1")
    )
    key_id: int = Field(default=0)
    # Base64-encoded 32-byte X25519 public prekey.
    public_key: str = Field(sa_type=String(128), max_length=128)
    # Base64-encoded Ed25519 signature over public_key by the identity key.
    signature: str = Field(sa_type=String(256), max_length=256)
    active: bool = Field(default=True, index=True)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class UserOneTimePreKey(SystemObject, table=True):
    """A single-use prekey (X3DH OPK) from a user's replenishable pool.

    Public-only. Fetching a prekey bundle consumes exactly one unconsumed OPK
    (marking it ``consumed``) so no two initiators reuse the same one-time key.
    Clients top the pool back up when it runs low.
    """

    __tablename__ = "user_one_time_prekey"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "device_id",
            "key_id",
            name="uq_user_one_time_prekey_user_device_key",
        ),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    # The E2EEDevice.device_id this prekey belongs to; 1 is the legacy identity.
    device_id: int = Field(
        default=1, sa_column=Column(Integer(), nullable=False, server_default="1")
    )
    key_id: int = Field(default=0)
    # Base64-encoded 32-byte X25519 public one-time prekey.
    public_key: str = Field(sa_type=String(128), max_length=128)
    consumed: bool = Field(default=False, index=True)
    consumed_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )


class E2EEDevice(SystemObject, table=True):
    """One device (one key store) of an account, for multi-device E2EE.

    See docs/roadmap/MULTI_DEVICE_E2EE.md. Each device has its own public
    identity keys and its own signed and one-time prekeys (rows in
    ``user_signed_prekey`` / ``user_one_time_prekey`` with this
    ``device_id``). ``device_id`` is assigned by the server, unique per user
    and never reused.

    Device 1 is the account's legacy identity: the ``user_identity_key`` row,
    which the old single-device endpoints keep acting on. A v2 client that
    holds that identity takes device 1 over by claiming it with a random
    ``claim_id``; the first claim wins.
    """

    __tablename__ = "e2ee_device"
    __table_args__ = (
        UniqueConstraint("user_id", "device_id", name="uq_e2ee_device_user_device"),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    device_id: int = Field(sa_column=Column(Integer(), nullable=False))
    # Set by the client, shown in device lists.
    name: Optional[str] = Field(default=None, sa_type=String(64), max_length=64)
    # Base64-encoded 32-byte Ed25519 public signing key.
    identity_key_ed25519: str = Field(sa_type=String(128), max_length=128)
    # Base64-encoded 32-byte X25519 public DH key.
    identity_key_x25519: str = Field(sa_type=String(128), max_length=128)
    registration_id: int = Field(default=0)
    # Comma-separated message formats the device speaks: dr-v1, dr-v2.
    protocols: str = Field(default="dr-v1", sa_type=String(64), max_length=64)
    # pending | active | inactive | revoked
    status: str = Field(default="pending", sa_type=String(16), index=True)
    # The legacy claim (device 1 only); never returned by the API.
    claim_id: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    last_seen_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    revoked_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class UserAccountKey(SystemObject, table=True):
    """An account's key and its signed device list (multi-device E2EE).

    See docs/roadmap/MULTI_DEVICE_E2EE.md. ``account_key_ed25519`` (AK) signs
    the device list; ``account_box_x25519`` (ABK) is the account's
    non-ratcheted sealing key. For an account that had a legacy identity they
    start out as device 1's identity keys, so its fingerprint and media grants
    carry over. Only public keys are stored.

    ``device_list`` is the signed statement exactly as the client sent it (a
    JSON string), so clients can check ``device_list_signature`` over the same
    bytes. ``rotations`` is a JSON list of signed account-key rotations.
    """

    __tablename__ = "user_account_key"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_account_key_user"),)

    user_id: int = Field(foreign_key="user.id", index=True)
    # Base64-encoded 32-byte Ed25519 public key (AK).
    account_key_ed25519: str = Field(sa_type=String(128), max_length=128)
    # Base64-encoded 32-byte X25519 public key (ABK).
    account_box_x25519: str = Field(sa_type=String(128), max_length=128)
    device_list: str = Field(sa_type=Text())
    # Base64-encoded Ed25519 signature by the AK over the list.
    device_list_signature: str = Field(sa_type=String(256), max_length=256)
    device_list_version: int = Field(default=0)
    rotations: str = Field(default="[]", sa_type=Text())
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class E2EEDeviceMessage(SystemObject, table=True):
    """An opaque blob left for one of an account's own devices.

    Used to link a device (the AK and ABK, boxed to the new device's identity
    key). Deleted once fetched, or after a day.
    """

    __tablename__ = "e2ee_device_message"

    user_id: int = Field(foreign_key="user.id", index=True)
    # The E2EEDevice.device_id it is for.
    device_id: int = Field(sa_column=Column(Integer(), nullable=False))
    # The device that left it, when the sender named one.
    sender_device_id: Optional[int] = Field(
        default=None, sa_column=Column(Integer(), nullable=True)
    )
    body: str = Field(sa_type=Text())
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True)
    )


class UserKeyBackup(SystemObject, table=True):
    """Passphrase-wrapped backup of a user's PRIVATE key bundle.

    The client derives a symmetric key from the user's passphrase
    (Argon2id/scrypt) and encrypts its private identity/prekey material with it,
    uploading only the resulting ciphertext plus the public KDF parameters and
    nonce needed to re-derive on another device. The server can never decrypt
    this blob — it holds no passphrase — so custody remains strictly with the
    end user while still enabling multi-device recovery.
    """

    __tablename__ = "user_key_backup"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_key_backup_user"),)

    user_id: int = Field(foreign_key="user.id", index=True)
    # Base64-encoded ciphertext of the private key bundle.
    ciphertext: str = Field(sa_type=Text())
    # KDF identifier, e.g. "argon2id" or "scrypt".
    kdf: str = Field(default="argon2id", sa_type=String(32), max_length=32)
    # Base64-encoded KDF salt.
    kdf_salt: str = Field(sa_type=String(128), max_length=128)
    # JSON-encoded KDF parameters (opslimit/memlimit or N/r/p).
    kdf_params: str = Field(sa_type=Text())
    # Base64-encoded AEAD nonce.
    nonce: str = Field(sa_type=String(128), max_length=128)
    version: int = Field(default=1)
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now())
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class EncryptedMessage(SystemObject, table=True):
    """An end-to-end-encrypted direct message (see docs/roadmap/E2EE.md).

    The server is zero-knowledge about the content: the plaintext body is
    encrypted client-side under a random per-message content key (CK) and only
    the resulting ``ciphertext`` is stored here. The CK is separately wrapped to
    each recipient's Double Ratchet session and stored in
    :class:`EncryptedMessageKey` — one row per recipient — so the server can
    fan a message out without ever holding a key that decrypts it.

    Paid/locked encrypted DMs work by withholding each recipient's wrapped-key
    row (``released=False``) until they pay; the ciphertext body is useless
    without the wrapped CK, so the server still never reads content.

    This is the encrypted analogue of :class:`DirectMessage`; the two coexist
    while a conversation transitions, but once a conversation is marked
    encrypted new plaintext ``DirectMessage`` rows are no longer created.
    """

    __tablename__ = "encrypted_message"

    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    sender_id: int = Field(foreign_key="user.id", index=True)
    # The sender's E2EEDevice.device_id; null for an old client (device 1).
    sender_device_id: Optional[int] = Field(
        default=None, sa_column=Column(Integer(), nullable=True)
    )

    # Opaque AEAD ciphertext of the message body (encrypted under the content
    # key). Base64 or the client's own framing — never interpreted server-side.
    ciphertext: str = Field(sa_type=Text())
    # Client-declared ciphertext scheme/version (e.g. "dr-v1"); opaque tag.
    algorithm: str = Field(default="dr-v1", sa_type=String(32), max_length=32)
    # Optional opaque associated-data / envelope metadata the client attaches.
    envelope: Optional[str] = Field(default=None, sa_type=Text())

    # Paid/locked encrypted DM (parity with DirectMessage).
    is_paid_content: bool = Field(default=False, index=True)
    price_scrip: Optional[Decimal] = Field(
        default=None, sa_column=Column(DECIMAL(precision=28, scale=10))
    )
    unlock_count: int = Field(default=0)
    revenue_scrip: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(precision=28, scale=10))
    )

    # Disappearing messages (parity with DirectMessage).
    expires_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), index=True)
    )
    is_ephemeral: bool = Field(default=False, index=True)

    reaction_count: int = Field(default=0)

    deleted: bool = Field(default=False)
    deleted_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


class EncryptedMessageKey(SystemObject, table=True):
    """A per-recipient wrapped content key + ratchet header for an E2EE DM.

    One row per recipient of an :class:`EncryptedMessage`. ``wrapped_key`` is
    the message content key encrypted to that recipient's Double Ratchet
    session, and ``header`` is the opaque ratchet header (sender ratchet public
    key + message counters) the recipient needs to derive the message key. Both
    are produced and consumed entirely client-side; the server only stores and
    serves them.

    For paid/locked messages, ``released`` starts ``False`` and is flipped to
    ``True`` only after the recipient pays, gating access to the wrapped key
    (and thus the plaintext) without the server ever reading content.

    With several devices per account (docs/roadmap/MULTI_DEVICE_E2EE.md) a row
    is for one device of the recipient: ``recipient_device_id``, null meaning
    device 1. Rows for the sender's own other devices have ``recipient_id``
    equal to the sender. ``algorithm`` is the key's own format (``dr-v1``,
    ``grp-dr-v1``, ``dr-v2``, ``rewrap-v2``), null on rows written before it
    existed, which take their message's.
    """

    __tablename__ = "encrypted_message_key"
    __table_args__ = (
        UniqueConstraint(
            "encrypted_message_id",
            "recipient_id",
            "recipient_device_id",
            name="uq_encrypted_message_key_msg_recipient_device",
        ),
    )

    encrypted_message_id: int = Field(foreign_key="encrypted_message.id", index=True)
    recipient_id: int = Field(foreign_key="user.id", index=True)
    # The recipient's E2EEDevice.device_id; null for device 1.
    recipient_device_id: Optional[int] = Field(
        default=None, sa_column=Column(Integer(), nullable=True)
    )
    algorithm: Optional[str] = Field(default=None, sa_type=String(32), max_length=32)
    # This key's X3DH envelope, for a dr-v1 key inside a dr-v2 message.
    envelope: Optional[str] = Field(default=None, sa_type=Text())

    # Content key wrapped to this recipient's ratchet session (opaque).
    wrapped_key: str = Field(sa_type=Text())
    # Opaque Double Ratchet header for this recipient (opaque).
    header: Optional[str] = Field(default=None, sa_type=Text())

    # Paid-content gate: only released (True) once the recipient has paid.
    released: bool = Field(default=True, index=True)

    delivered_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    read_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class FederatedEncryptedMessage(SystemObject, table=True):
    """A cross-domain end-to-end encrypted direct message (Phase E4).

    Carries an opaque encrypted DM between two domains. The sending domain
    records an outbound (``direction="out"``) row and relays a signed
    ``EncryptedDM`` envelope to the recipient's home domain, which stores an
    inbound (``direction="in"``) row and raises a local notification. Every
    payload field (``ciphertext``, ``wrapped_key``, ``header``) is produced and
    consumed entirely client-side under the pairwise Double Ratchet session, so
    the sending domain, any relay, and the receiving domain all forward opaque
    bytes they cannot read.
    """

    __tablename__ = "federated_encrypted_message"

    # Globally-unique federation Object-ID of the relayed envelope.
    object_id: str = Field(sa_type=String(512), max_length=512, unique=True, index=True)
    # "in" (received for a local recipient) or "out" (sent by a local user).
    direction: str = Field(sa_type=String(3), index=True)

    # Full ``@user@domain`` addresses of the endpoints.
    sender: str = Field(sa_type=String(512), max_length=512, index=True)
    recipient: str = Field(sa_type=String(512), max_length=512, index=True)
    sender_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    recipient_domain: str = Field(sa_type=String(253), max_length=253, index=True)

    # Local user this row belongs to (recipient for "in", sender for "out").
    local_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )

    # Opaque, client-encrypted payload (server/relay never decrypts).
    ciphertext: str = Field(sa_type=Text())
    wrapped_key: str = Field(sa_type=Text())
    header: Optional[str] = Field(default=None, sa_type=Text())
    algorithm: str = Field(default="dr-v1", sa_type=String(32), max_length=32)
    # Optional opaque conversation correlation tag (e.g. a client-chosen id).
    conversation_ref: Optional[str] = Field(
        default=None, sa_type=String(256), max_length=256, index=True
    )

    read_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True))
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )


class FederatedMediaGrant(SystemObject, table=True):
    """A cross-domain wrapped-CEK grant for encrypted media (M4).

    See docs/roadmap/ENCRYPTED_MEDIA_STORE.md. When an owner grants a *federated*
    actor ``@bob@peer`` access to an encrypted media object, the origin domain
    relays a signed ``EncryptedMediaGrant`` envelope to the grantee's home
    domain, which stores an inbound (``direction="in"``) row here so the remote
    user can discover the object and later pull the ciphertext (from the origin
    over the signed S2S transport) plus their own opaque ``wrapped_cek``, then
    decrypt entirely client-side. The origin records a symmetric outbound
    (``direction="out"``) row. Neither domain nor any relay ever holds the CEK
    or the plaintext — ``wrapped_cek`` is sealed to the grantee's published key.
    """

    __tablename__ = "federated_media_grant"

    # Globally-unique federation Object-ID of the grant envelope.
    object_id: str = Field(sa_type=String(512), max_length=512, unique=True, index=True)
    # "in" (received for a local grantee) or "out" (sent by a local owner).
    direction: str = Field(sa_type=String(3), index=True)

    # Domain hosting the ciphertext blob (the owner's home domain).
    origin_domain: str = Field(sa_type=String(253), max_length=253, index=True)
    # The origin's ``UserFile.id`` for the encrypted media object.
    media_object_id: int = Field(index=True)
    cek_version: int = Field(default=1, index=True)

    # Full ``@user@domain`` addresses of owner + grantee.
    owner: str = Field(sa_type=String(512), max_length=512, index=True)
    grantee: str = Field(sa_type=String(512), max_length=512, index=True)
    grantee_domain: str = Field(sa_type=String(253), max_length=253, index=True)

    # Local user this row belongs to (grantee for "in", owner for "out").
    local_user_id: Optional[int] = Field(
        default=None, foreign_key="user.id", index=True
    )

    # Opaque sealed CEK (base64). Server never opens it.
    wrapped_cek: str = Field(sa_type=Text())
    wrap_algorithm: str = Field(
        default="crypto_box_seal", sa_type=String(32), max_length=32
    )
    grantee_identity_key_id: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128
    )

    # Non-secret decryption metadata the grantee needs to open the ciphertext.
    encryption_algorithm: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64
    )
    encryption_nonce: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128
    )
    checksum_sha256: Optional[str] = Field(
        default=None, sa_type=String(128), max_length=128
    )
    file_size: Optional[int] = Field(default=None)
    original_name: Optional[str] = Field(
        default=None, sa_type=String(512), max_length=512
    )
    mime_type: Optional[str] = Field(default=None, sa_type=String(255), max_length=255)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), index=True
        ),
    )


class Memory(SystemObject, table=True):
    """A durable, per-account semantic memory leaf for bots.

    Backs the "remembers you / remembers the thread" bot behavior (see
    docs/roadmap/durable-bot-memory.md in the atxcf-catx repo). Each row is
    owned by an account (``user_id``) — a bot manages only its OWN memory,
    which is the per-account isolation boundary.

    ``audience`` scopes visibility: ``public`` | ``user:<id>`` |
    ``group:<convo>``. Recall filters by the audiences allowed in the caller's
    current reply context, so a fact learned in a DM (``user:<id>``) is never
    returned in a public context. Upsert key is
    (user_id, subject_type, subject_id, slot): summaries replace, facts dedup
    by a content-hash slot. ``embedding`` (optional, JSON list of floats)
    enables cosine-ranked recall; when absent, recall falls back to
    salience x recency.
    """

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "subject_type",
            "subject_id",
            "slot",
            name="uix_memory_leaf",
        ),
    )

    user_id: int = Field(foreign_key="user.id", index=True)
    subject_type: str = Field(sa_type=String(16), max_length=16, index=True)
    subject_id: str = Field(sa_type=String(128), max_length=128, index=True)
    slot: str = Field(sa_type=String(96), max_length=96)
    kind: str = Field(sa_type=String(16), max_length=16, index=True)
    content: str = Field(sa_type=Text())
    audience: str = Field(sa_type=String(160), max_length=160, index=True)
    salience: float = Field(default=0.5)
    source_ref: Optional[str] = Field(default=None, sa_type=String(160), max_length=160)
    embedding: Optional[str] = Field(default=None, sa_type=Text())

    expires_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), index=True),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
        ),
    )


# ---------------------------------------------------------------------------
# FreeIPA (docs/roadmap/FREEIPA_INTEGRATION.md): what txwtf pushed into a
# FreeIPA domain, SSH keys, and the machines registered through txwtf.
# ---------------------------------------------------------------------------


class FreeIPAAccountState(str, PyEnum):
    PENDING = "pending"  # eligible, not pushed yet
    ACTIVE = "active"  # pushed and enabled
    DISABLED = "disabled"  # pushed and locked (disabled here, or no longer eligible)
    CONFLICT = "conflict"  # its uid is taken by an account txwtf did not create
    ERROR = "error"  # the last push failed; reason says why


class FreeIPAAccount(SQLModel, table=True):
    """A txwtf user's account in FreeIPA (D1, D4).

    A row exists once a user has been eligible. It is the record of ownership:
    txwtf modifies, disables and enables only the IPA users it has a row for,
    and a row is ``linked`` when an admin adopted an IPA account that txwtf did
    not create. ``uid`` is unique, so two txwtf users can never map to one IPA
    account; a user whose computed uid is held by another row is a conflict.
    """

    __tablename__ = "freeipa_account"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", unique=True)
    uid: str = Field(sa_type=String(64), max_length=64, unique=True)
    # An admin's choice of uid, used instead of the computed one.
    uid_override: Optional[str] = Field(default=None, sa_type=String(64), max_length=64)
    state: str = Field(
        default=FreeIPAAccountState.PENDING.value, sa_type=String(16), max_length=16
    )
    reason: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    linked: bool = Field(default=False)
    # Whether the account exists in FreeIPA (made by txwtf, or linked).
    created_in_ipa: bool = Field(default=False)
    ssh_keys_hash: Optional[str] = Field(
        default=None, sa_type=String(64), max_length=64
    )
    synced_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class FreeIPAGroupMap(SQLModel, table=True):
    """A txwtf group whose membership is pushed to a FreeIPA group (D5)."""

    __tablename__ = "freeipa_group_map"

    id: Optional[int] = Field(default=None, primary_key=True)
    group_id: int = Field(foreign_key="group.id", unique=True)
    ipa_name: str = Field(sa_type=String(255), max_length=255, unique=True)
    # True when a machine grant made it, not an admin's mapping: it goes when
    # the last grant does.
    implicit: bool = Field(default=False)
    # Whether txwtf created the IPA group. Only then does unmapping delete it;
    # a group that already existed keeps everything but txwtf's members.
    created_in_ipa: bool = Field(default=False)
    created_by: Optional[int] = Field(default=None, foreign_key="user.id")
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class UserSSHKey(SQLModel, table=True):
    """One SSH public key on a user's profile (D7), as parsed by
    txwtf.core.ssh_keys and pushed to FreeIPA as ``ipasshpubkey``."""

    __tablename__ = "user_ssh_key"
    __table_args__ = (
        UniqueConstraint("user_id", "fingerprint", name="uix_user_ssh_key_fp"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    key_type: str = Field(sa_type=String(64), max_length=64)
    key_data: str = Field(sa_type=Text())
    comment: str = Field(default="", sa_type=String(255), max_length=255)
    fingerprint: str = Field(sa_type=String(64), max_length=64)
    bits: Optional[int] = Field(default=None)
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class MachineState(str, PyEnum):
    REGISTERED = "registered"  # a host in FreeIPA, not enrolled yet
    ENROLLED = "enrolled"  # FreeIPA holds a keytab for it
    ERROR = "error"  # the last change could not be pushed; reason says why


class Machine(SQLModel, table=True):
    """A machine registered through txwtf: one FreeIPA host, with one HBAC rule
    and one sudo rule named ``<prefix>m<id>`` (D7)."""

    __tablename__ = "machine"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(sa_type=String(63), max_length=63)
    fqdn: str = Field(sa_type=String(253), max_length=253, unique=True)
    owner_user_id: int = Field(foreign_key="user.id", index=True)
    description: str = Field(default="", sa_type=String(255), max_length=255)
    state: str = Field(
        default=MachineState.REGISTERED.value, sa_type=String(16), max_length=16
    )
    reason: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    enrolled_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    synced_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )


class MachineGrant(SQLModel, table=True):
    """Access to a machine for one user or one group; ``sudo`` adds root (D7).
    The owner's access is implicit and has no row."""

    __tablename__ = "machine_grant"
    __table_args__ = (
        UniqueConstraint("machine_id", "user_id", name="uix_machine_grant_user"),
        UniqueConstraint("machine_id", "group_id", name="uix_machine_grant_group"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    machine_id: int = Field(foreign_key="machine.id", index=True)
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    group_id: Optional[int] = Field(default=None, foreign_key="group.id", index=True)
    sudo: bool = Field(default=False)
    granted_by: Optional[int] = Field(default=None, foreign_key="user.id")
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now()),
    )
