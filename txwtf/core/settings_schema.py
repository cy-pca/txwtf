"""
What TX.WTF's settings are: their paths, types and secrets (LC2).

docs/roadmap/LIBCVC_INTEGRATION.md section 3. Settings live in ``state_node``
(``txwtf.core.model.StateNode``), keyed by a dotted path, each with a ``type``:

- ``str``, ``int``, ``float``, ``decimal`` and ``datetime`` (ISO 8601) keep the
  text they were written with, once it parses as that type;
- ``bool`` is ``true`` or ``false``, whichever of ``1``/``0``, ``true``/``false``,
  ``True``/``False``, ``yes``/``no`` or ``on``/``off`` was written;
- ``json`` is JSON text. A setting stored as comma-separated values is a JSON
  list of its items.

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
LEGACY_PY = "py"  # a bool as "True" / "False" (str() of a Python bool)
LEGACY_CSV = "csv"  # a JSON list as its items joined with ","

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class ValueError_(ValueError):
    """A value that isn't its setting's type."""


@dataclass(frozen=True)
class Spec:
    """A known setting: its type, its legacy spelling, and whether it's secret."""

    type: str = "str"
    legacy: str = LEGACY_TEXT
    secret: bool = False


STR = Spec()
INT = Spec("int")
FLOAT = Spec("float")
DECIMAL = Spec("decimal")
DATETIME = Spec("datetime")
JSON = Spec("json")
CSV = Spec("json", LEGACY_CSV)
BOOL_01 = Spec("bool", LEGACY_01)
BOOL_TF = Spec("bool", LEGACY_TF)
BOOL_PY = Spec("bool", LEGACY_PY)
SECRET = Spec(secret=True)


# -- paths ---------------------------------------------------------------------------


def split(path: str) -> List[str]:
    """A path's segments. Raises ValueError for one that isn't a path."""
    if not isinstance(path, str) or not path:
        raise ValueError(f"settings: {path!r} is not a path")
    segs = path.split(".")
    for s in segs:
        check_segment(s)
    return segs


def check_segment(seg: str) -> str:
    """``seg`` if it can name a node: libcvc allows any text but a dot; TX.WTF also
    refuses empty segments, surrounding whitespace and more than 256 characters."""
    if not isinstance(seg, str) or not seg or "." in seg or seg != seg.strip():
        raise ValueError(f"settings: {seg!r} can't name a node")
    if len(seg) > 256:
        raise ValueError("settings: a segment is longer than 256 characters")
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
    so ``%`` and ``.`` are escaped (``%25``, ``%2E``), and a key that is empty or
    has surrounding whitespace is escaped whole."""
    if not isinstance(key, str):
        raise ValueError("settings: a preference key is text")
    if key and key == key.strip():
        seg = key.replace("%", "%25").replace(".", "%2E")
    else:
        seg = "".join(f"%{b:02X}" for b in key.encode("utf-8")) or "%"
    return seg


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
    """Whether the setting at ``path`` holds a secret: a known secret path, or a
    leaf named like one. (Its ancestors don't make it one; see ``secret_segment``.)"""
    segs = path.split(".")
    return is_secret_var(segs[-1], segs[:-1])


def secret_segment(path: str) -> bool:
    """Whether any segment of ``path``, with the segments above it, is secret. The
    owner and group settings tiers can't read below such a segment."""
    segs = path.split(".")
    return any(is_secret_var(segs[i], segs[:i]) for i in range(len(segs)))


# -- values --------------------------------------------------------------------------


def parse_bool(text: Any) -> bool:
    if isinstance(text, bool):
        return text
    if isinstance(text, int):
        return text != 0
    t = str(text).strip().lower()
    if t in _TRUE:
        return True
    if t in _FALSE:
        return False
    try:
        return int(t) != 0
    except ValueError:
        raise ValueError_(f"{text!r} is not a boolean") from None


def _csv_items(text: str) -> List[str]:
    return [] if text == "" else text.split(",")


def encode(type_: str, value: Any, legacy: str = LEGACY_TEXT) -> Optional[str]:
    """The stored text for ``value`` as ``type_``, or None for no value. Raises
    ``ValueError_`` when it isn't one.

    ``value`` may be the type's Python value or text. Text keeps its spelling (a
    decimal's ``"0.050"`` stays so) except for booleans, which become
    ``true``/``false``, and for a ``LEGACY_CSV`` setting, whose text is split
    into a JSON list. For a typed setting, None, ``""`` and ``"None"`` are no
    value (``str(None)`` is how the shims' callers clear one).
    """
    if type_ not in TYPES:
        raise ValueError_(f"{type_!r} is not a setting type")
    if type_ == "str":
        if value is None:
            return None
        return value if isinstance(value, str) else str(value)
    if value is None or (isinstance(value, str) and value in ("", "None")):
        if not (type_ == "json" and legacy == LEGACY_CSV and value == ""):
            return None
    try:
        if type_ == "bool":
            return "true" if parse_bool(value) else "false"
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
                raise ValueError_(f"{value!r} is not a finite decimal")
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
    except (ValueError, TypeError, InvalidOperation, ArithmeticError) as e:
        raise ValueError_(f"{value!r} is not a {type_}") from e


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
    raise ValueError_(f"{type_!r} is not a setting type")


def legacy_text(type_: str, text: Optional[str], legacy: str = LEGACY_TEXT):
    """What a shim returns for stored text: the text, except a boolean in the
    setting's legacy spelling and a CSV list joined again. None stays None."""
    if text is None:
        return None
    if type_ == "bool":
        b = parse_bool(text)
        if legacy == LEGACY_01:
            return "1" if b else "0"
        if legacy == LEGACY_PY:
            return "True" if b else "False"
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
# path not here is a str. The legacy spelling is what that setting's readers
# parse: "1"/"0" for the email.*, miab.*, flat federation.*, traffic.backfill.*,
# passwd_*_enabled settings and the like (they compare with "1" or call int());
# "true"/"false" for retention, registration, square, calls, guests and
# monetization (one compares with "true", and monetization's go to clients as
# they are).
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
    "site_logo_file_id": INT,
    "site_logo_small_file_id": INT,
    "login_hero_file_id": INT,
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
    "passwd_special_sym_enabled": BOOL_01,
    "passwd_minimum_len_enabled": BOOL_01,
    "passwd_maximum_len_enabled": BOOL_01,
    "passwd_digit_enabled": BOOL_01,
    "passwd_upper_enabled": BOOL_01,
    "passwd_lower_enabled": BOOL_01,
    "system_timezone": STR,
    "email_validate_deliv_enabled": BOOL_01,
    "user_away_timeout": INT,
    "activity_excluded_endpoints": CSV,
    "background.mode": STR,
    "background.webgl.type": STR,
    "background.attachment.id": INT,
    "background.attachment.fit": STR,
    "background.videos.ids": CSV,
    "background.videos.fit": STR,
    "background.videos.cycle": BOOL_01,
    "groups.default_group": STR,
    "groups.default_description": STR,
    "groups.default_admin_group": STR,
    "groups.default_admin_description": STR,
    "registration.invite_only": BOOL_TF,
    # Mail (txwtf.core.email, mailinabox, mail_crypto, mail_pricing)
    "email.smtp.host": STR,
    "email.smtp.port": INT,
    "email.smtp.username": STR,
    "email.smtp.password": SECRET,
    "email.smtp.use_tls": BOOL_01,
    "email.smtp.use_ssl": BOOL_01,
    "email.smtp.from_address": STR,
    "email.smtp.from_name": STR,
    "email.imap.host": STR,
    "email.imap.port": INT,
    "email.imap.username": STR,
    "email.imap.password": SECRET,
    "email.imap.use_ssl": BOOL_01,
    "email.enabled": BOOL_01,
    "miab.api_url": STR,
    "miab.admin_email": STR,
    "miab.admin_password": SECRET,
    "miab.default_domain": STR,
    "miab.default_quota_mb": INT,
    "miab.managed_domains": CSV,
    "miab.verify_ssl": BOOL_01,
    "miab.enabled": BOOL_01,
    "miab.auto_provision_on_register": BOOL_01,
    "miab.encryption_key": SECRET,
    "mail_alias_create_scrip_price": DECIMAL,
    "mail_alias_create_scrip_price.*": DECIMAL,
    "mail_quota_upgrade_scrip_per_gb": DECIMAL,
    "mail_quota_upgrade_scrip_per_gb.*": DECIMAL,
    # Billing (txwtf.core.square, scrip, monetization)
    "square.application_id": STR,
    "square.access_token": SECRET,
    "square.location_id": STR,
    "square.webhook_signature_key": SECRET,
    "square.environment": STR,
    "square.enabled": BOOL_TF,
    "scrip.max_issuance": DECIMAL,
    "scrip.cents_per_scrip": INT,
    "scrip.grace_days": INT,
    "scrip.warn_thresholds_days": CSV,
    "monetization.platform_tip_fee_percent": DECIMAL,
    "monetization.platform_unlock_fee_percent": DECIMAL,
    "monetization.platform_dm_unlock_fee_percent": DECIMAL,
    "monetization.revenue_share_percent": DECIMAL,
    "monetization.revenue_share_interval_hours": INT,
    "monetization.default_monetized": BOOL_TF,
    "monetization.show_share_percent": BOOL_TF,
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
    "traffic.backfill.done": BOOL_01,
    "traffic.backfill.until": DATETIME,
    "traffic.backfill.seam_hours": BOOL_01,
    "traffic.backfill.cursor": INT,
    "traffic.country_policy": JSON,
    "traffic.public_stats": JSON,
    # Calls and guests (txwtf.core.calls, guests)
    "calls.enabled": BOOL_TF,
    "calls.allow_anonymous": BOOL_TF,
    "calls.max_members": INT,
    "calls.ring_seconds": INT,
    "calls.history_days": INT,
    "calls.relay_url": STR,
    "guests.enabled": BOOL_TF,
    "guests.offer_merge_on_signin": BOOL_TF,
    "guests.idle_days": INT,
    "guests.salt": SECRET,
    "guests.group_id": INT,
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
    "federation.enabled": BOOL_01,
    "federation.peering_policy": STR,
    "federation.signing_private_pem": SECRET,
    "federation.auth_enabled": BOOL_01,
    "federation.auth_provisioning": STR,
    "federation.auth_min_trust": DECIMAL,
    "federation.auth_email_trust_floor": DECIMAL,
    "federation.auth_default_groups": CSV,
    "federation.auth_allow_discovery": BOOL_01,
    "oidc.signing_private_pem": SECRET,
    "oidc.subject_format": STR,
    # Preferences: a user's own text, whatever the key
    "users.*.prefs.*": STR,
}
for _t in _RETENTION_TYPES:
    KNOWN[f"retention.{_t}.days"] = INT
    KNOWN[f"retention.{_t}.enabled"] = BOOL_TF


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
        spec = Spec(spec.type, spec.legacy, True)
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


_index_patterns()


# -- access --------------------------------------------------------------------------

# state_acl's rows when LC2 creates the table. They give today's access exactly:
# the root row is the settings permission codes (txwtf.core.codes), the
# ...AsOwner and ...AsGroup tiers follow each node's owner_id, and a secret path
# is for SettingRead and SettingSet alone. users.<id> is also its user's
# (txwtf.core.settings.can_read). site.public, readable by anyone, comes with
# LC3, when it is published.
TIER_READ = "SettingRead|SettingReadAsOwner|SettingReadAsGroup"
TIER_WRITE = "SettingSet|SettingsSetAsOwner|SettingsSetAsGroup"
ANYONE = "*"


def default_acl() -> List[Tuple[str, str, str]]:
    rows = [("", TIER_READ, TIER_WRITE)]
    rows += [(p, "SettingRead", "SettingSet") for p in sorted(SECRET_PATHS)]
    return rows
