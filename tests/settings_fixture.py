"""
A realistic copy of an instance's settings in the old tables, for LC2's tests.

``seed(conn)`` writes ``globalsettings`` and ``userpreference`` rows the way
TX.WTF's code wrote them before LC2 (docs/roadmap/LIBCVC_INTEGRATION.md
section 3): every setting the code reads, in the spelling its writer used, and
the rest of what a live database holds:

- intermediate rows with no value, and lazily materialized defaults;
- the flat ``_fed_*`` rows beside the ``federation`` tree;
- per-user private retention policies (``retention.content.private.u<id>``);
- preferences, some with keys that aren't path segments;
- two root rows for one setting (tx.wtf had two ``retention`` roots), an
  orphan, a setting owned by a user, values that don't parse as their type;
- the secrets (made-up values: ``SECRETS`` names them, for tests that check no
  secret ever leaves the table).
"""

from datetime import datetime, timezone

import sqlalchemy as sa

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

GS = sa.table(
    "globalsettings",
    sa.column("id", sa.Integer),
    sa.column("var", sa.String),
    sa.column("val", sa.Text),
    sa.column("parent_id", sa.Integer),
    sa.column("user_id", sa.Integer),
    sa.column("created_time", sa.DateTime(timezone=True)),
    sa.column("modified_time", sa.DateTime(timezone=True)),
    sa.column("accessed_time", sa.DateTime(timezone=True)),
)
PREF = sa.table(
    "userpreference",
    sa.column("id", sa.Integer),
    sa.column("user_id", sa.Integer),
    sa.column("key", sa.String),
    sa.column("value", sa.String),
    sa.column("created_time", sa.DateTime(timezone=True)),
    sa.column("modified_time", sa.DateTime(timezone=True)),
)

# Users the rows refer to (ids; the test makes them).
ALICE, BOB = 2, 3

# Made-up secrets. Each is distinctive, so a test can search a dump for it.
SECRETS = {
    "email.smtp.password": "SECRET-smtp-pw-7f3a",
    "email.imap.password": "SECRET-imap-pw-91c2",
    "square.access_token": "SECRET-sq-token-55aa",
    "square.webhook_signature_key": "SECRET-sq-whk-0b0b",
    "miab.admin_password": "SECRET-miab-pw-c0de",
    "miab.encryption_key": "SECRET-fernet-key-aGVsbG8gd29ybGQ=",
    "guests.salt": "5ec2e7" * 10 + "abcd",
    "federation.signing_private_pem": (
        "-----BEGIN PRIVATE KEY-----\nSECRET-ed25519-MC4CAQAwBQYDK2VwBCIE\n"
        "-----END PRIVATE KEY-----\n"
    ),
    "oidc.signing_private_pem": (
        "-----BEGIN PRIVATE KEY-----\nSECRET-rsa-MIIEvQIBADANBgkqhkiG9w0B\n"
        "-----END PRIVATE KEY-----\n"
    ),
}

# (dotted tree path, value as the old code stored it). Order is insertion order.
TREE = [
    ("site_logo", "/static/img/atxcf_logo_small.jpg"),
    ("site_logo_small", "/static/img/cropped-atxcf_logo_small-32x32.jpg"),
    ("site_logo_file_id", "None"),
    ("site_logo_small_file_id", "42"),
    ("login_hero_file_id", "789"),
    ("login_hero_url", "None"),
    ("site_title", "tx.wtf"),
    ("site_description", "carpe pecuniam"),
    ("site_default_theme", ""),
    ("site_url", "https://tx.wtf"),
    ("default_avatar", "/static/img/atxcf_logo_small.jpg"),
    ("default_avatar_file_id", "7"),
    ("default_card", "/static/img/20200126_atxcf_bg_sq-1.png"),
    ("default_header", "/static/img/20200126_atxcf_bg_sq-1.png"),
    ("passwd_special_symbols", "$@#%"),
    ("passwd_minimum_length", "8"),
    ("passwd_maximum_length", "64"),
    ("passwd_special_sym_enabled", "1"),
    ("passwd_minimum_len_enabled", "1"),
    ("passwd_maximum_len_enabled", "1"),
    ("passwd_digit_enabled", "1"),
    ("passwd_upper_enabled", "0"),
    ("passwd_lower_enabled", "1"),
    ("system_timezone", "America/Chicago"),
    ("email_validate_deliv_enabled", "0"),
    ("user_away_timeout", "60"),
    ("activity_excluded_endpoints", "/api/health,/api/version,/ws/"),
    ("background.mode", "videos"),
    ("background.webgl.type", "earth"),
    ("background.attachment.id", ""),
    ("background.attachment.fit", "cover"),
    ("background.videos.ids", "11,12,13"),
    ("background.videos.fit", "cover"),
    ("background.videos.cycle", "0"),
    ("groups.default_group", "user"),
    ("groups.default_description", "default user group"),
    ("groups.default_admin_group", "root"),
    ("groups.default_admin_description", "default admin group"),
    ("registration.invite_only", "false"),
    ("email.smtp.host", "smtp.example.com"),
    ("email.smtp.port", "587"),
    ("email.smtp.username", "postmaster@example.com"),
    ("email.smtp.password", SECRETS["email.smtp.password"]),
    ("email.smtp.use_tls", "1"),
    ("email.smtp.use_ssl", "0"),
    ("email.smtp.from_address", "noreply@example.com"),
    ("email.smtp.from_name", "tx.wtf"),
    ("email.imap.host", "imap.example.com"),
    ("email.imap.port", "993"),
    ("email.imap.username", "postmaster@example.com"),
    ("email.imap.password", SECRETS["email.imap.password"]),
    ("email.imap.use_ssl", "1"),
    ("email.enabled", "0"),  # off, so a test that registers users sends no mail
    ("miab.api_url", "https://box.example.com"),
    ("miab.admin_email", "admin@example.com"),
    ("miab.admin_password", SECRETS["miab.admin_password"]),
    ("miab.default_domain", "example.com"),
    ("miab.default_quota_mb", "1024"),
    ("miab.managed_domains", "example.com,tx.wtf"),
    ("miab.verify_ssl", "1"),
    ("miab.enabled", "0"),
    ("miab.auto_provision_on_register", "1"),
    ("miab.encryption_key", SECRETS["miab.encryption_key"]),
    ("mail_alias_create_scrip_price", "500.00"),
    ("mail_alias_create_scrip_price.tx-wtf", "100"),
    ("mail_quota_upgrade_scrip_per_gb.tx-wtf", "50"),  # its parent: no value
    ("square.application_id", "sq0idp-abc"),
    ("square.access_token", SECRETS["square.access_token"]),
    ("square.location_id", "LOC123"),
    ("square.webhook_signature_key", SECRETS["square.webhook_signature_key"]),
    ("square.environment", "sandbox"),
    ("square.enabled", "true"),
    ("scrip.max_issuance", "100000000"),
    ("scrip.cents_per_scrip", "100"),
    ("scrip.grace_days", "3"),
    ("scrip.warn_thresholds_days", "7,3,1"),
    ("monetization.platform_tip_fee_percent", "0.0"),
    ("monetization.platform_unlock_fee_percent", "0.10"),
    ("monetization.platform_dm_unlock_fee_percent", "0.0"),
    ("monetization.revenue_share_percent", "0.20"),
    ("monetization.revenue_share_interval_hours", "24"),
    ("monetization.default_monetized", "false"),
    ("monetization.show_share_percent", "true"),
    ("monetization.promotion_basic_price", "100"),
    ("monetization.promotion_standard_price", "500"),
    ("monetization.promotion_premium_price", "2000"),
    ("monetization.score_weight_views", "1.0"),
    ("monetization.score_weight_reactions", "3.0"),
    ("monetization.score_weight_replies", "5.0"),
    ("monetization.score_weight_tips", "10.0"),
    ("monetization.score_weight_unlocks", "10.0"),
    ("monetization.score_weight_posts", "2.0"),
    ("monetization.score_window_days", "30"),
    ("monetization.payout_min_score", "0"),
    (
        "monetization.payout_tiers",
        '[{"name": "gold", "min_score": "100", "multiplier": "2"}]',
    ),
    ("retention.request_logs.days", "30"),
    ("retention.request_logs.enabled", "true"),
    ("retention.system_logs.days", "1095"),
    ("retention.system_logs.enabled", "false"),
    ("retention.traffic_10s.days", "2"),
    ("retention.traffic_10s.enabled", "true"),
    ("retention.content.local_public_post_days", "0"),
    ("retention.content.local_public_media_days", "30"),
    ("retention.content.private.u2.post_days", "7"),
    ("retention.content.private.u2.media_days", "0"),
    ("retention.content.private.u3.post_days", "14"),
    (
        "retention.peer_policies",
        '{"peer.example": {"media_days": 30, "message_days": 14, "object_days": 30}}',
    ),
    ("traffic.rollup.tier_1m", "2026-12-09T11:59:00+00:00"),
    ("traffic.rollup.tier_1h", "2026-12-09T11:00:00+00:00"),
    ("traffic.backfill.done", "1"),
    ("traffic.backfill.until", "2026-11-01T00:00:00+00:00"),
    ("traffic.backfill.seam_hours", "0"),
    ("traffic.backfill.cursor", "123456"),
    (
        "traffic.country_policy",
        '{"admit_unknown": true, "countries": ["KP"], "exempt_backchannel": true, '
        '"exempt_federation": true, "exempt_user_ids": [], "mode": "deny"}',
    ),
    (
        "traffic.public_stats",
        '{"enabled": true, "hidden_sections": [], "max_countries": 20, "min_clients": 5}',
    ),
    ("calls.enabled", "true"),
    ("calls.allow_anonymous", "false"),
    ("calls.max_members", "8"),
    ("calls.ring_seconds", "45"),
    ("calls.history_days", "90"),
    ("calls.relay_url", "wss://tx.wtf/relay"),
    ("guests.enabled", "true"),
    ("guests.offer_merge_on_signin", "true"),
    ("guests.idle_days", "30"),
    ("guests.salt", SECRETS["guests.salt"]),
    ("guests.group_id", "9001"),  # no group has this id: the guests group is made
    ("media_store.max_encrypted_bytes", "26214400"),
    ("federation.transfer_max_per_tx", "10000"),
    ("federation.reserve_max", "100000"),
    ("federation.swap_default_spread", "0.03"),
    ("federation.transfer_min_trust", "0.25"),
    ("federation.supported_currencies", "SCRIP,USD"),
    ("federation.msg_rate_window_seconds", "60"),
    ("federation.msg_rate_max_per_window", "600"),
    ("federation.msg_coalesce_window_seconds", "5"),
    ("federation.msg_shed_trust_threshold", "0.4"),
    ("federation.msg_shed_priority_max", "3"),
    ("federation.search_fanout_timeout_seconds", "2.0"),
    ("federation.search_max_results_per_peer", "10"),
    ("federation.search_max_cached_results", "50"),
    ("federation.search_rate_max_per_window", "10"),
    ("federation.search_rate_window_seconds", "60"),
    ("federation.search_min_trust", "0.25"),
    # Set through PUT /site/setting by someone: a setting the code doesn't know.
    ("ui.feed_page_size", "40"),
]

# A value that doesn't parse as its setting's type: it stays str, as it was.
UNTYPED = [("media_store.max_grants_per_object", "lots")]

# The flat _fed_* rows: root rows whose var is a dotted path.
FLAT = [
    ("federation.local_domain", "tx.wtf"),
    ("federation.enabled", "1"),
    ("federation.peering_policy", "allowlist"),
    ("federation.signing_private_pem", SECRETS["federation.signing_private_pem"]),
    ("federation.auth_enabled", "1"),
    ("federation.auth_provisioning", "linked_only"),
    ("federation.auth_default_groups", "user,federated-users"),
    ("federation.auth_allow_discovery", "0"),
    ("oidc.signing_private_pem", SECRETS["oidc.signing_private_pem"]),
    ("oidc.subject_format", "uuid"),
]

# (user_id, key, value)
PREFS = [
    (ALICE, "theme", "dark"),
    (ALICE, "post-truncation-length", "300"),
    (ALICE, "feed.layout", "grid"),  # a dot: escaped in the path
    (BOB, "theme", "light"),
    (BOB, "50%", "half"),  # a percent sign: escaped
]

# A setting a user (owner tier) created through set_setting: owned by them.
OWNED = [(("alice_note",), "mine", ALICE)]


def seed(conn) -> dict:
    """Write the rows; returns {path: id} of the tree rows (dotted path -> row id)."""
    ids = {}
    next_id = [1]

    def row(var, val, parent_id, user_id=None):
        rid = next_id[0]
        next_id[0] += 1
        conn.execute(
            GS.insert().values(
                id=rid,
                var=var,
                val=val,
                parent_id=parent_id,
                user_id=user_id,
                created_time=NOW,
                modified_time=NOW,
                accessed_time=NOW,
            )
        )
        return rid

    def put(segs, val, user_id=None):
        parent = None
        for i, seg in enumerate(segs):
            path = ".".join(segs[: i + 1])
            last = i == len(segs) - 1
            if path not in ids:
                ids[path] = row(
                    seg, val if last else None, parent, user_id if last else None
                )
            elif last:
                conn.execute(GS.update().where(GS.c.id == ids[path]).values(val=val))
            parent = ids[path]

    for path, val in TREE + UNTYPED:
        put(path.split("."), val)
    for segs, val, owner in OWNED:
        put(list(segs), val, owner)
    for var, val in FLAT:
        ids["flat:" + var] = row(var, val, None)
    # A second root "retention" row, made after the first (tx.wtf had one), with
    # a child the old code never read.
    dup = row("retention", None, None)
    row("request_logs", None, dup)
    ids["dup:retention"] = dup
    # An orphan: its parent row is gone.
    ids["orphan"] = row("lost", "x", 99999)
    for i, (uid, key, value) in enumerate(PREFS, start=1):
        conn.execute(
            PREF.insert().values(
                id=i,
                user_id=uid,
                key=key,
                value=value,
                created_time=NOW,
                modified_time=NOW,
            )
        )
    return ids
