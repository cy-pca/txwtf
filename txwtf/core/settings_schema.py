"""
What TX.WTF's settings are: their paths, types and secrets (LC2).

docs/roadmap/LIBCVC_INTEGRATION.md section 3. Settings live in ``state_node``
(``txwtf.core.model.StateNode``), keyed by a dotted path, each with a ``type``:

- ``str``, ``int``, ``float``, ``decimal`` and ``datetime`` (ISO 8601) keep the
  text they were written with, once it parses as that type;
- ``bool`` is ``true`` or ``false``. Each boolean setting takes only the
  spellings its own readers understand today (``Words``): ``email.enabled``'s
  reader compares with ``"1"``, so ``"true"`` there means off, and isn't
  taken as on. A value outside them isn't a boolean;
- ``json`` is JSON text. A setting stored as comma-separated values is a JSON
  list of its items.

A value that isn't its setting's type stays ``str`` when it's imported (its
readers go on reading it as they did) and is refused when it's written.

This module is the table of the settings TX.WTF knows (``KNOWN``): each one's
type, whether it holds a secret, and how the shims (``get_setting`` and the
other functions in ``txwtf.core`` that predate the tree) spell it for the code
that reads it. That spelling is ``legacy``: some readers compare a boolean with
``"1"``, others with ``"true"``, and a list setting is read with ``split(",")``.
A path TX.WTF doesn't know is a ``str``.

It has no imports from the rest of TX.WTF, so the migration can use it.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

TYPES = ("str", "int", "float", "bool", "decimal", "datetime", "json")

# How a shim spells a value for the code that predates the tree. Only booleans and
# comma-separated lists differ from the stored text.
LEGACY_TEXT = ""  # the stored text
LEGACY_01 = "01"  # a bool as "1" / "0"
LEGACY_TF = "tf"  # a bool as "true" / "false"
LEGACY_CSV = "csv"  # a JSON list as its items joined with ","


class ValueError_(ValueError):
    """A value that isn't its setting's type."""


@dataclass(frozen=True)
class Words:
    """The spellings a boolean setting's readers understand: ``true`` and ``false``
    hold them after ``strip`` and ``fold`` (lower case), if the readers do those."""

    true: frozenset
    false: frozenset
    fold: bool = False
    strip: bool = False

    def read(self, text: str) -> Optional[bool]:
        t = text.strip() if self.strip else text
        t = t.lower() if self.fold else t
        if t in self.true:
            return True
        if t in self.false:
            return False
        return None


# ``== "1"`` (email.*, miab.*, traffic.backfill.*) and ``int()`` readers
# (passwd_*_enabled, email_validate_deliv_enabled, background.videos.cycle).
EQ1 = Words(frozenset({"1"}), frozenset({"0"}))
# ``.lower() == "true"``: registration.invite_only, monetization.show_share_percent.
LOWER_TRUE = Words(frozenset({"true"}), frozenset({"false"}), fold=True)
# Sent to clients as it is: monetization.default_monetized.
EXACT_TF = Words(frozenset({"true"}), frozenset({"false"}))
# fed_auth._truthy, calls._bool, guests._as_bool, square._parse_bool.
TOLERANT = Words(
    frozenset({"1", "true", "yes", "on"}),
    frozenset({"0", "false", "no", "off"}),
    fold=True,
    strip=True,
)
# is_federation_enabled: no "on".
FEDERATION = Words(
    frozenset({"1", "true", "yes"}), frozenset({"0", "false", "no"}), True, True
)
# get_retention_enabled: ``value.lower() in ("true", "1", "yes")``, no strip.
RETENTION = Words(
    frozenset({"true", "1", "yes"}), frozenset({"false", "0", "no"}), True
)


@dataclass(frozen=True)
class Spec:
    """A known setting: its type, its legacy spelling, whether it's secret, a
    boolean's ``words``, and whether ``""`` and ``"None"`` are no value
    (``nullable``: its readers take them as unset, as they take a missing one)."""

    type: str = "str"
    legacy: str = LEGACY_TEXT
    secret: bool = False
    words: Optional[Words] = None
    nullable: bool = False


STR = Spec()
INT = Spec("int")
ID = Spec("int", nullable=True)  # a file id cleared with "None" or ""
FLOAT = Spec("float")
DECIMAL = Spec("decimal")
PRICE = Spec("decimal", nullable=True)  # a mail price cleared with ""
DATETIME = Spec("datetime")
JSON = Spec("json")
CSV = Spec("json", LEGACY_CSV)
BOOL_EQ1 = Spec("bool", LEGACY_01, words=EQ1)
BOOL_LOWER_TRUE = Spec("bool", LEGACY_TF, words=LOWER_TRUE)
BOOL_EXACT = Spec("bool", LEGACY_TF, words=EXACT_TF)
BOOL_TOLERANT_TF = Spec("bool", LEGACY_TF, words=TOLERANT)
BOOL_TOLERANT_01 = Spec("bool", LEGACY_01, words=TOLERANT)
BOOL_FEDERATION = Spec("bool", LEGACY_01, words=FEDERATION)
BOOL_RETENTION = Spec("bool", LEGACY_TF, words=RETENTION)
SECRET = Spec(secret=True)


# -- paths ---------------------------------------------------------------------------


# state_node.path's length: MySQL keys a utf8mb4 column of at most 768 characters.
MAX_PATH = 768


def split(path: str) -> List[str]:
    """A path's segments. Raises ValueError for one that isn't a path, or is
    longer than ``MAX_PATH``."""
    if not isinstance(path, str) or not path:
        raise ValueError("settings: not a path")
    if len(path) > MAX_PATH:
        raise ValueError(f"settings: a path is longer than {MAX_PATH} characters")
    segs = path.split(".")
    for s in segs:
        check_segment(s)
    return segs


def check_segment(seg: str) -> str:
    """``seg`` if it can name a node: libcvc allows any text but a dot; TX.WTF also
    refuses empty segments and surrounding whitespace."""
    if not isinstance(seg, str) or not seg or "." in seg or seg != seg.strip():
        raise ValueError("settings: a segment can't name a node")
    return seg


def join(*segs: Any) -> str:
    return ".".join(check_segment(str(s)) for s in segs)


def parent(path: str) -> str:
    """The parent's path, or "" for a node at the root."""
    return path.rpartition(".")[0]


def prefixes(path: str) -> List[str]:
    """Every path from the root down to ``path``: ``a``, ``a.b``, ``a.b.c``."""
    segs = path.split(".")
    return [".".join(segs[: i + 1]) for i in range(len(segs))]


def under(path: str, prefix: str) -> bool:
    """Whether ``path`` is ``prefix`` or below it ("" is the whole tree)."""
    return not prefix or path == prefix or path.startswith(prefix + ".")


# -- per-user data -------------------------------------------------------------------

USERS = "users"
PREFS = "prefs"


def pref_segment(key: str) -> str:
    """A preference key as a path segment. A key is any text up to 256 characters,
    so ``%`` and ``.`` are escaped (``%25``, ``%2E``), and so is whitespace at
    either end (its UTF-8 bytes); the empty key is ``%``. Little else grows, so a
    key's path stays within ``MAX_PATH`` unless it's nearly all dots."""
    if not isinstance(key, str):
        raise ValueError("settings: a preference key is text")
    if not key:
        return "%"
    lead = len(key) - len(key.lstrip())
    tail = len(key.rstrip())
    out = []
    for i, ch in enumerate(key):
        if ch == "%":
            out.append("%25")
        elif ch == ".":
            out.append("%2E")
        elif i < lead or i >= tail:
            out.append("".join(f"%{b:02X}" for b in ch.encode("utf-8")))
        else:
            out.append(ch)
    return "".join(out)


def pref_key(seg: str) -> str:
    """The preference key a segment names (``pref_segment``'s inverse)."""
    if seg == "%":
        return ""
    out = bytearray()
    i = 0
    raw = seg.encode("utf-8")
    while i < len(raw):
        if raw[i : i + 1] == b"%" and i + 3 <= len(raw):
            try:
                out.append(int(raw[i + 1 : i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        out.append(raw[i])
        i += 1
    return out.decode("utf-8")


def pref_path(user_id: int, key: str) -> str:
    return f"{USERS}.{int(user_id)}.{PREFS}.{pref_segment(key)}"


def user_of(path: str) -> Optional[int]:
    """The user ``users.<id>.*`` belongs to, or None for any other path."""
    segs = path.split(".")
    if len(segs) >= 2 and segs[0] == USERS and segs[1].isdigit():
        return int(segs[1])
    return None


# A user's private content-retention policy was kept at
# ``retention.content.private.u<id>.<leaf>``; LC2 moves it under the user,
# ``users.<id>.retention.content.private.<leaf>``. The shims translate the old
# path, so txwtf.core.content_retention reads and writes it unchanged.
_PRIVATE_RETENTION = ("retention", "content", "private")
_UID = re.compile(r"^u(\d+)$")


def legacy_path(segments: Sequence[str]) -> str:
    """The path for a legacy setting's segments (``get_setting(session, *segments)``)."""
    segs = list(segments)
    n = len(_PRIVATE_RETENTION)
    if len(segs) > n and tuple(segs[:n]) == _PRIVATE_RETENTION:
        m = _UID.match(segs[n])
        if m:
            return ".".join([USERS, m.group(1), *_PRIVATE_RETENTION, *segs[n + 1 :]])
    return ".".join(segs)


def private_retention_alias(user_id: int) -> str:
    return f"u{int(user_id)}"


# The old path the moved policies hang from, which is in the tree for the shims
# while any user has one.
PRIVATE_RETENTION = ".".join(_PRIVATE_RETENTION)


# -- secrets -------------------------------------------------------------------------

# Settings that hold a secret, by path. Secrets never enter the in-memory tree:
# they stay in state_node, readable only through the settings service, and the
# tree holds ``<path>.set``. The first eight are the credentials LC2's survey
# found; guests.salt (C1a) came after it.
SECRET_PATHS = frozenset(
    {
        "email.smtp.password",
        "email.imap.password",
        "square.access_token",
        "square.webhook_signature_key",
        "miab.admin_password",
        "miab.encryption_key",
        "federation.signing_private_pem",
        "oidc.signing_private_pem",
        "guests.salt",
    }
)

# As a backstop, a segment whose name contains one of these holds a secret
# wherever it sits. "passwd" is absent on purpose: the passwd_* settings are the
# password policy, not passwords.
SECRET_MARKERS = (
    "private_pem",
    "private_key",
    "signing_private",
    "_pem",
    "password",
    "client_secret",
    "secret_key",
    "access_key_secret",
    "access_token",
    "refresh_token",
    "api_key",
    "signature_key",
    "encryption_key",
)


def is_secret_var(var: Optional[str], parents: Sequence[str] = ()) -> bool:
    """Whether the setting ``var`` under ``parents`` holds a secret."""
    if not var:
        return False
    v = str(var).lower()
    if any(marker in v for marker in SECRET_MARKERS):
        return True
    path = ".".join([str(p).lower() for p in parents] + [v])
    return path in SECRET_PATHS


def is_secret(path: str) -> bool:
    """Whether the setting at ``path`` holds a secret: a known secret path, or one
    with any segment named like one (``oidc.client_secret.value`` and
    ``retention.oidc_refresh_tokens.days`` both are). The settings tiers have
    never read below such a segment."""
    return secret_segment(path)


def secret_segment(path: str) -> bool:
    """Whether any segment of ``path``, with the segments above it, is secret. The
    owner and group settings tiers can't read below such a segment."""
    segs = path.split(".")
    return any(is_secret_var(segs[i], segs[:i]) for i in range(len(segs)))


# -- values --------------------------------------------------------------------------


def parse_bool(text: Any) -> bool:
    """A stored boolean (``true``/``false``), or a Python bool."""
    if isinstance(text, bool):
        return text
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValueError_("not a stored boolean")


def _csv_items(text: str) -> List[str]:
    return [] if text == "" else text.split(",")


def encode(
    type_: str,
    value: Any,
    legacy: str = LEGACY_TEXT,
    *,
    words: Optional[Words] = None,
    nullable: bool = False,
) -> Optional[str]:
    """The stored text for ``value`` as ``type_``, or None for no value. Raises
    ``ValueError_`` when it isn't one. The error never quotes the value.

    ``value`` may be the type's Python value or text. Text keeps its spelling (a
    decimal's ``"0.050"`` stays so), except:

    - a boolean's text becomes ``true``/``false`` if it's one of ``words``
      (with no ``words``, only ``true`` and ``false`` are booleans);
    - a ``LEGACY_CSV`` setting's text is split into a JSON list.

    None is no value. So are ``""`` and ``"None"`` for a ``nullable`` setting,
    whose readers take them as unset.
    """
    if type_ not in TYPES:
        raise ValueError_("not a setting type")
    if value is None:
        return None
    if type_ == "str":
        return value if isinstance(value, str) else str(value)
    if nullable and isinstance(value, str) and value in ("", "None"):
        return None
    try:
        if type_ == "bool":
            if isinstance(value, bool):
                return "true" if value else "false"
            b = (words or EXACT_TF).read(value) if isinstance(value, str) else None
            if b is None:
                raise ValueError_("not one of this setting's boolean spellings")
            return "true" if b else "false"
        if type_ == "int":
            if isinstance(value, bool):
                return "1" if value else "0"
            if isinstance(value, int):
                return str(value)
            int(str(value))
            return str(value)
        if type_ == "float":
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return repr(float(value))
            float(str(value))
            return str(value)
        if type_ == "decimal":
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, float):
                raise ValueError_("a decimal setting takes text or a Decimal")
            d = Decimal(str(value))
            if not d.is_finite():
                raise ValueError_("not a finite decimal")
            return str(value)
        if type_ == "datetime":
            if isinstance(value, datetime):
                return value.isoformat()
            datetime.fromisoformat(str(value))
            return str(value)
        # json
        if isinstance(value, str):
            if legacy == LEGACY_CSV:
                return json.dumps(_csv_items(value))
            json.loads(value)
            return value
        return json.dumps(value, sort_keys=True)
    except ValueError_:
        raise
    except (ValueError, TypeError, InvalidOperation, ArithmeticError):
        raise ValueError_(
            f"not {'an' if type_[0] in 'aeiou' else 'a'} {type_}"
        ) from None


def decode(type_: str, text: Optional[str]) -> Any:
    """The Python value of stored text: str, int, float, bool, Decimal, datetime,
    or the JSON value; None for no value."""
    if text is None:
        return None
    if type_ == "str":
        return text
    if type_ == "bool":
        return parse_bool(text)
    if type_ == "int":
        return int(text)
    if type_ == "float":
        return float(text)
    if type_ == "decimal":
        return Decimal(text)
    if type_ == "datetime":
        return datetime.fromisoformat(text)
    if type_ == "json":
        return json.loads(text)
    raise ValueError_("not a setting type")


def encode_for(path: str, value: Any) -> Optional[str]:
    """``encode`` by ``path``'s known spec."""
    spec = spec_for(path)
    return encode(
        spec.type, value, spec.legacy, words=spec.words, nullable=spec.nullable
    )


def legacy_text(type_: str, text: Optional[str], legacy: str = LEGACY_TEXT):
    """What a shim returns for stored text: the text, except a boolean in the
    setting's legacy spelling and a CSV list joined again. None stays None."""
    if text is None:
        return None
    if type_ == "bool":
        b = parse_bool(text)
        if legacy == LEGACY_01:
            return "1" if b else "0"
        return "true" if b else "false"
    if type_ == "json" and legacy == LEGACY_CSV:
        try:
            items = json.loads(text)
        except ValueError:
            return text
        if isinstance(items, list):
            return ",".join(str(i) for i in items)
    return text


# -- the settings TX.WTF knows -------------------------------------------------------

# Each known path, or a pattern with "*" for one segment, from LC2's survey of the
# call sites (every get_setting, set_setting, _fed_get and _fed_set in txwtf/). A
# path not here is a str. A boolean's legacy spelling is its writers' ("1"/"0"
# for email.*, miab.*, the flat federation.* rows, traffic.backfill.* and
# passwd_*_enabled; "true"/"false" for retention, registration, square, calls,
# guests and monetization), and its words are what its readers understand.
_RETENTION_TYPES = (
    "request_logs",
    "system_logs",
    "exchange_logs",
    "ledger_entries",
    "cached_stats",
    "candlesticks",
    "notifications",
    "oidc_codes",
    "oidc_tokens",
    "oidc_refresh_tokens",
    "oidc_device_codes",
    "traffic_10s",
    "traffic_1m",
    "traffic_1h",
)

KNOWN: Dict[str, Spec] = {
    # The site (txwtf.core)
    "site_logo": STR,
    "site_logo_small": STR,
    "site_logo_file_id": ID,
    "site_logo_small_file_id": ID,
    "login_hero_file_id": ID,
    "login_hero_url": STR,
    "site_title": STR,
    "site_description": STR,
    "site_default_theme": STR,
    "site_url": STR,
    "default_avatar": STR,
    "default_avatar_file_id": INT,
    "default_card": STR,
    "default_header": STR,
    "passwd_special_symbols": STR,
    "passwd_minimum_length": INT,
    "passwd_maximum_length": INT,
    "passwd_special_sym_enabled": BOOL_EQ1,
    "passwd_minimum_len_enabled": BOOL_EQ1,
    "passwd_maximum_len_enabled": BOOL_EQ1,
    "passwd_digit_enabled": BOOL_EQ1,
    "passwd_upper_enabled": BOOL_EQ1,
    "passwd_lower_enabled": BOOL_EQ1,
    "system_timezone": STR,
    "email_validate_deliv_enabled": BOOL_EQ1,
    "user_away_timeout": INT,
    "activity_excluded_endpoints": CSV,
    "background.mode": STR,
    "background.attachment.id": ID,
    "background.attachment.fit": STR,
    "background.videos.ids": CSV,
    "background.videos.fit": STR,
    "background.videos.cycle": BOOL_EQ1,
    "groups.default_group": STR,
    "groups.default_description": STR,
    "groups.default_admin_group": STR,
    "groups.default_admin_description": STR,
    "registration.invite_only": BOOL_LOWER_TRUE,
    # Mail (txwtf.core.email, mailinabox, mail_crypto, mail_pricing)
    "email.smtp.host": STR,
    "email.smtp.port": INT,
    "email.smtp.username": STR,
    "email.smtp.password": SECRET,
    "email.smtp.use_tls": BOOL_EQ1,
    "email.smtp.use_ssl": BOOL_EQ1,
    "email.smtp.from_address": STR,
    "email.smtp.from_name": STR,
    "email.imap.host": STR,
    "email.imap.port": INT,
    "email.imap.username": STR,
    "email.imap.password": SECRET,
    "email.imap.use_ssl": BOOL_EQ1,
    "email.enabled": BOOL_EQ1,
    "miab.api_url": STR,
    "miab.admin_email": STR,
    "miab.admin_password": SECRET,
    "miab.default_domain": STR,
    "miab.default_quota_mb": INT,
    "miab.managed_domains": CSV,
    "miab.verify_ssl": BOOL_EQ1,
    "miab.enabled": BOOL_EQ1,
    "miab.auto_provision_on_register": BOOL_EQ1,
    "miab.encryption_key": SECRET,
    "mail_alias_create_scrip_price": PRICE,
    "mail_alias_create_scrip_price.*": PRICE,
    "mail_quota_upgrade_scrip_per_gb": PRICE,
    "mail_quota_upgrade_scrip_per_gb.*": PRICE,
    # Billing (txwtf.core.square, scrip, monetization)
    "square.application_id": STR,
    "square.access_token": SECRET,
    "square.location_id": STR,
    "square.webhook_signature_key": SECRET,
    "square.environment": STR,
    "square.enabled": BOOL_TOLERANT_TF,
    "scrip.max_issuance": DECIMAL,
    "scrip.cents_per_scrip": INT,
    "scrip.grace_days": INT,
    "scrip.warn_thresholds_days": CSV,
    "monetization.platform_tip_fee_percent": DECIMAL,
    "monetization.platform_unlock_fee_percent": DECIMAL,
    "monetization.platform_dm_unlock_fee_percent": DECIMAL,
    "monetization.revenue_share_percent": DECIMAL,
    "monetization.revenue_share_interval_hours": INT,
    "monetization.default_monetized": BOOL_EXACT,
    "monetization.show_share_percent": BOOL_LOWER_TRUE,
    "monetization.promotion_basic_price": DECIMAL,
    "monetization.promotion_standard_price": DECIMAL,
    "monetization.promotion_premium_price": DECIMAL,
    "monetization.score_weight_views": DECIMAL,
    "monetization.score_weight_reactions": DECIMAL,
    "monetization.score_weight_replies": DECIMAL,
    "monetization.score_weight_tips": DECIMAL,
    "monetization.score_weight_unlocks": DECIMAL,
    "monetization.score_weight_posts": DECIMAL,
    "monetization.score_window_days": INT,
    "monetization.payout_min_score": DECIMAL,
    "monetization.payout_tiers": JSON,
    # Retention (txwtf.core.retention, content_retention)
    "retention.content.local_public_post_days": INT,
    "retention.content.local_public_media_days": INT,
    "retention.peer_policies": JSON,
    "users.*.retention.content.private.post_days": INT,
    "users.*.retention.content.private.media_days": INT,
    # Traffic (txwtf.core.traffic, country_policy, public_stats)
    "traffic.rollup.tier_1m": DATETIME,
    "traffic.rollup.tier_1h": DATETIME,
    "traffic.backfill.done": BOOL_EQ1,
    "traffic.backfill.until": DATETIME,
    "traffic.backfill.seam_hours": BOOL_EQ1,
    "traffic.backfill.cursor": INT,
    "traffic.country_policy": JSON,
    "traffic.public_stats": JSON,
    # Calls and guests (txwtf.core.calls, guests)
    "calls.enabled": BOOL_TOLERANT_TF,
    "calls.allow_anonymous": BOOL_TOLERANT_TF,
    "calls.max_members": INT,
    "calls.ring_seconds": INT,
    "calls.history_days": INT,
    "calls.relay_url": STR,
    "guests.enabled": BOOL_TOLERANT_TF,
    "guests.offer_merge_on_signin": BOOL_TOLERANT_TF,
    "guests.idle_days": INT,
    "guests.salt": SECRET,
    "guests.group_id": INT,
    # FreeIPA (txwtf.core.freeipa; docs/roadmap/FREEIPA_INTEGRATION.md)
    "freeipa.enabled": BOOL_EQ1,
    "freeipa.server": STR,
    "freeipa.address": STR,
    "freeipa.username": STR,
    "freeipa.password": SECRET,
    "freeipa.ca_file": STR,
    "freeipa.timeout_seconds": INT,
    "freeipa.max_concurrency": INT,
    "freeipa.max_retries": INT,
    # (txwtf.core.freeipa_sync)
    "freeipa.host_domain": STR,
    "freeipa.name_prefix": STR,
    "freeipa.sync_federated": BOOL_EQ1,
    "freeipa.max_uid_length": INT,
    # Media (txwtf.core.media_store)
    "media_store.max_encrypted_bytes": INT,
    "media_store.max_grants_per_object": INT,
    # Federation: the tree (fed_value, fed_messaging, fed_search) and the flat
    # rows _fed_get and _fed_set kept beside it, folded in by LC2
    "federation.transfer_max_per_tx": DECIMAL,
    "federation.reserve_max": DECIMAL,
    "federation.swap_default_spread": DECIMAL,
    "federation.transfer_min_trust": DECIMAL,
    "federation.supported_currencies": CSV,
    "federation.msg_rate_window_seconds": INT,
    "federation.msg_rate_max_per_window": INT,
    "federation.msg_coalesce_window_seconds": INT,
    "federation.msg_shed_trust_threshold": DECIMAL,
    "federation.msg_shed_priority_max": INT,
    "federation.search_fanout_timeout_seconds": FLOAT,
    "federation.search_max_results_per_peer": INT,
    "federation.search_max_cached_results": INT,
    "federation.search_rate_max_per_window": INT,
    "federation.search_rate_window_seconds": INT,
    "federation.search_min_trust": DECIMAL,
    "federation.local_domain": STR,
    "federation.enabled": BOOL_FEDERATION,
    "federation.peering_policy": STR,
    "federation.signing_private_pem": SECRET,
    "federation.auth_enabled": BOOL_TOLERANT_01,
    "federation.auth_provisioning": STR,
    "federation.auth_min_trust": DECIMAL,
    "federation.auth_email_trust_floor": DECIMAL,
    "federation.auth_default_groups": CSV,
    "federation.auth_allow_discovery": BOOL_TOLERANT_01,
    "oidc.signing_private_pem": SECRET,
    "oidc.subject_format": STR,
    # Preferences: a user's own text, whatever the key
    "users.*.prefs.*": STR,
}
for _t in _RETENTION_TYPES:
    KNOWN[f"retention.{_t}.days"] = INT
    KNOWN[f"retention.{_t}.enabled"] = BOOL_RETENTION


def spec_for(path: str) -> Spec:
    """The known spec for ``path`` (an exact entry before a pattern), else ``STR``,
    with ``secret`` set for a secret path."""
    spec = KNOWN.get(path)
    if spec is None:
        segs = path.split(".")
        for pattern, s in _PATTERNS:
            if len(pattern) == len(segs) and all(
                p == "*" or p == g for p, g in zip(pattern, segs)
            ):
                spec = s
                break
    if spec is None:
        spec = STR
    if not spec.secret and is_secret(path):
        spec = Spec(spec.type, spec.legacy, True, spec.words, spec.nullable)
    return spec


_PATTERNS: List[Tuple[Tuple[str, ...], Spec]] = []


def _index_patterns() -> None:
    _PATTERNS[:] = sorted(
        ((tuple(k.split(".")), v) for k, v in KNOWN.items() if "*" in k),
        key=lambda kv: sum(1 for p in kv[0] if p == "*"),
    )


def known_paths() -> Iterable[str]:
    """Every known path without a pattern segment."""
    return sorted(k for k in KNOWN if "*" not in k)


def is_known(path: str) -> bool:
    """Whether ``path`` is a setting TX.WTF knows, exactly or by a pattern."""
    if path in KNOWN:
        return True
    segs = path.split(".")
    return any(
        len(pattern) == len(segs)
        and all(p == "*" or p == g for p, g in zip(pattern, segs))
        for pattern, _ in _PATTERNS
    )


# The flat _fed_* rows, folded into the tree by LC2. The old get_setting and
# set_setting never reached them (a var is an identifier; these hold dots), so
# the shims keep them for _fed_get, _fed_set and the service alone.
FLAT_PATHS = frozenset(
    {
        "federation.local_domain",
        "federation.enabled",
        "federation.peering_policy",
        "federation.signing_private_pem",
        "federation.auth_enabled",
        "federation.auth_provisioning",
        "federation.auth_min_trust",
        "federation.auth_email_trust_floor",
        "federation.auth_default_groups",
        "federation.auth_allow_discovery",
        "oidc.signing_private_pem",
        "oidc.subject_format",
    }
)

# A deleted setting's row: kept, with no value, so its rev only ever goes up
# (a new write to the path continues from it). It's in no tree.
GONE = "gone"

# Preferences, as the old userpreference table held them: a key of up to 256
# characters, a value of up to 512; and at most this many a user.
MAX_PREF_KEY = 256
MAX_PREF_VALUE = 512
MAX_PREFS_PER_USER = 256


_index_patterns()


# -- access --------------------------------------------------------------------------
#
# state_acl says who may read and write the settings under a path prefix, for
# everything that reads the tree on a caller's behalf: GET /settings/tree, and
# LC3's publishing to Ariadne clients. The rule:
#
# - The row whose prefix covers the path at a segment boundary, longest first,
#   decides ("" covers every path; "email" covers "email" and "email.smtp.host",
#   not "emails"). No row: nobody.
# - ``read_code`` (which also governs has and list) and ``write_code`` are
#   ``|``-separated tokens. A caller holding any of them is allowed:
#   - a permission code name (``PermissionCode``);
#   - ``*``: anyone, signed in or not;
#   - ``@owner``: the user a ``users.<id>`` path belongs to.
#   An empty or NULL column is nobody: the setting is the service's own.
# - The system principal (user 0) is the service and is always allowed. A caller
#   who holds every code (an is_admin user, or bootstrap) holds each code a row
#   names, but isn't ``@owner`` and doesn't pass an empty column.
#
# The first rows (``default_acl``) allow no user or guest anything but their own
# users.<id>. Only admins (the one group holding SettingRead and SettingSet)
# read or write the rest. The two signing keys are for the service alone.
# site.public, readable by anyone, comes with LC3, when it is published. The
# old functions (get_setting and the rest, txwtf.core.settings's shims) keep
# their own checks, today's, outside users.<id> and the service's own settings.
ANYONE = "*"
OWNER = "@owner"
# Keys only the service reads and writes (_fed_get, _fed_set, the OIDC module).
SERVICE_ONLY = frozenset({"federation.signing_private_pem", "oidc.signing_private_pem"})


def default_acl() -> List[Tuple[str, str, str]]:
    rows = [("", "SettingRead", "SettingSet")]
    rows += [
        (p, "SettingRead", "SettingSet") for p in sorted(SECRET_PATHS - SERVICE_ONLY)
    ]
    rows += [(p, "", "") for p in sorted(SERVICE_ONLY)]
    # A user's own data (preferences, a private retention policy). They write
    # their preferences through the preference functions, which check that.
    rows += [(USERS, OWNER, "SettingSet")]
    return rows


def acl_row(rows: Iterable[Sequence], path: str) -> Optional[Tuple]:
    """The row that decides ``path``: the longest prefix that covers it."""
    best = None
    for row in rows:
        if under(path, row[0]) and (best is None or len(row[0]) > len(best[0])):
            best = tuple(row)
    return best


def acl_allows(
    rows: Iterable[Sequence],
    path: str,
    op: str,
    *,
    user_id: Optional[int],
    codes: Optional[Iterable[str]],
) -> bool:
    """Whether a caller may ``op`` (read, has, list or write) ``path``. ``user_id``
    is the caller (0 for the system, None for nobody signed in) and ``codes`` the
    permission code names they hold (None: every code)."""
    if user_id == 0:
        return True
    row = acl_row(rows, path)
    if row is None:
        return False
    tokens = [
        t.strip() for t in ((row[2] if op == "write" else row[1]) or "").split("|")
    ]
    held = None if codes is None else set(codes)
    for t in tokens:
        if not t:
            continue
        if t == ANYONE:
            return True
        if t == OWNER:
            if user_id is not None and user_of(path) == user_id:
                return True
        elif user_id is not None and (held is None or t in held):
            return True
    return False
