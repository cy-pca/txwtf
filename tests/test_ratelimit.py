"""Tests for the general request rate limiter.

Covers txwtf.core.ratelimit (policies, windows, trusted-proxy client identity)
and txwtf.api.ratelimit (route->tier mapping, the ASGI middleware, 429 shape).

The limiter is disabled under pytest by default so it cannot make unrelated
tests flaky; every test here force-enables it via TXWTF_RATE_LIMIT_ENABLED and
resets the shared counters in setUp.
"""

import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import anyio
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import txwtf.core as txwtf_core
from txwtf.api import create_app
from txwtf.api.ratelimit import (
    WS_CLOSE_RATE_LIMITED,
    RateLimitMiddleware,
    WebSocketGuard,
    resolve_tier,
    websocket_identity,
)
from txwtf.core import gen_user, ratelimit as rl
from txwtf.core.ratelimit import RatePolicy, client_identity
from tests.utils import reset_test_database


def _test_db_url():
    """The DB the suite is running against (never hard-code the filename)."""
    return (
        os.environ.get("TXWTF_API_DB_URL")
        or os.environ.get("TXWTF_API_DATABASE_URL")
        or "sqlite+aiosqlite://"
    )


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers or {},
    ) as ac:
        yield ac


class TestClientIdentity(unittest.TestCase):
    """The address a request is charged to must not be forgeable."""

    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("TXWTF_TRUSTED_PROXIES", None)

    def tearDown(self):
        self._env.stop()

    def test_direct_client_cannot_forge_its_address(self):
        # A public peer connecting directly: its X-Forwarded-For is a lie and
        # must be ignored entirely, otherwise the limiter is evaded by simply
        # rotating the header.
        self.assertEqual(
            client_identity("203.0.113.7", "1.2.3.4"),
            "203.0.113.7",
        )
        self.assertEqual(
            client_identity("203.0.113.7", "1.2.3.4, 5.6.7.8"),
            "203.0.113.7",
        )

    def test_trusted_proxy_yields_real_client_from_right(self):
        # nginx's $proxy_add_x_forwarded_for APPENDS the observed peer, so with
        # a client-supplied prefix the REAL address is the right-most entry.
        # Taking the left-most (what remote_addr does) would take the forgery.
        self.assertEqual(
            client_identity("172.17.0.1", "1.2.3.4, 203.0.113.7"),
            "203.0.113.7",
        )

    def test_trusted_hops_are_skipped(self):
        self.assertEqual(
            client_identity("127.0.0.1", "203.0.113.7, 10.0.0.5, 172.17.0.1"),
            "203.0.113.7",
        )

    def test_trusted_proxy_without_forwarded_header_uses_peer(self):
        self.assertEqual(client_identity("10.0.0.5", None), "10.0.0.5")
        self.assertEqual(client_identity("10.0.0.5", ""), "10.0.0.5")

    def test_all_trusted_chain_charges_the_proxy(self):
        self.assertEqual(client_identity("10.0.0.5", "10.0.0.6, 10.0.0.7"), "10.0.0.5")

    def test_garbage_entries_are_skipped(self):
        self.assertEqual(
            client_identity("172.17.0.1", "not-an-ip, 203.0.113.9"),
            "203.0.113.9",
        )

    def test_explicit_trusted_proxy_list_overrides_default(self):
        os.environ["TXWTF_TRUSTED_PROXIES"] = "198.51.100.0/24"
        # A private-range peer is no longer trusted once an explicit list is set.
        self.assertEqual(client_identity("10.0.0.5", "203.0.113.7"), "10.0.0.5")
        # ...and the configured proxy is.
        self.assertEqual(client_identity("198.51.100.9", "203.0.113.7"), "203.0.113.7")

    def test_missing_peer_is_not_a_crash(self):
        self.assertEqual(client_identity(None, None), "unknown")

    def test_direct_v6_client_cannot_forge_its_address(self):
        self.assertEqual(
            client_identity("2001:db8:1:2::7", "2001:db8:dead::1, 1.2.3.4"),
            "2001:db8:1:2::7",
        )

    def test_v6_proxy_chain_yields_the_client_from_the_right(self):
        # A v6 loopback or ULA hop is our own infrastructure.
        self.assertEqual(
            client_identity("::1", "2001:db8:dead::1, 2001:db8:1:2::7, fd00::5"),
            "2001:db8:1:2::7",
        )
        self.assertEqual(
            client_identity("fd00::1", "2001:db8:dead::1, 2001:db8:1:2::7"),
            "2001:db8:1:2::7",
        )

    def test_a_link_local_hop_does_not_unlock_the_forwarded_header(self):
        # Any neighbour on the proxy's segment has a link-local address
        # without routing, so it is not a trusted proxy by default: what it
        # forwards is ignored, and it is the client itself.
        self.assertEqual(client_identity("fe80::abcd", "6.6.6.6"), "fe80::abcd")
        self.assertEqual(
            client_identity("fe80::abcd%eth0", "6.6.6.6"), "fe80::abcd%eth0"
        )
        self.assertEqual(
            client_identity("127.0.0.1", "6.6.6.6, fe80::abcd"), "fe80::abcd"
        )
        # A deployment whose proxy reaches it over link-local lists it.
        os.environ["TXWTF_TRUSTED_PROXIES"] = "127.0.0.0/8,fe80::/10"
        self.assertEqual(client_identity("fe80::1", "6.6.6.6"), "6.6.6.6")

    def test_mixed_family_chains(self):
        self.assertEqual(client_identity("fd00::5", "203.0.113.7"), "203.0.113.7")
        self.assertEqual(
            client_identity("10.0.0.5", "2001:db8:1:2::7, 172.17.0.1"),
            "2001:db8:1:2::7",
        )

    def test_mapped_peers_are_checked_and_written_as_ipv4(self):
        # A dual-stack socket reports an IPv4 proxy as ::ffff:a.b.c.d.
        self.assertEqual(
            client_identity("::ffff:172.17.0.1", "1.2.3.4, 203.0.113.7"),
            "203.0.113.7",
        )
        self.assertEqual(
            client_identity("::FFFF:127.0.0.1", "2001:db8:1:2::7"), "2001:db8:1:2::7"
        )
        # An untrusted mapped peer is still untrusted, and is its IPv4 address.
        self.assertEqual(
            client_identity("::ffff:203.0.113.9", "1.2.3.4"), "203.0.113.9"
        )
        self.assertEqual(
            client_identity("127.0.0.1", "::ffff:203.0.113.9"), "203.0.113.9"
        )

    def test_bracketed_v6_entries(self):
        for entry in ("[2001:db8:1:2::7]", "[2001:db8:1:2::7]:8443"):
            self.assertEqual(
                client_identity("127.0.0.1", entry), "2001:db8:1:2::7", entry
            )
        # A bracket that doesn't close is junk, and skipped.
        self.assertEqual(
            client_identity("127.0.0.1", "203.0.113.7, [2001:db8::1"), "203.0.113.7"
        )

    def test_explicit_v6_trusted_proxy_list(self):
        os.environ["TXWTF_TRUSTED_PROXIES"] = "2001:db8:ffff::/48"
        self.assertEqual(client_identity("::1", "2001:db8:1:2::7"), "::1")
        self.assertEqual(
            client_identity("2001:db8:ffff::10", "2001:db8:1:2::7"), "2001:db8:1:2::7"
        )


class TestClientBucket(unittest.TestCase):
    """IPv4 addresses are their own bucket; IPv6 addresses share their /64's."""

    def test_ipv4_is_unchanged(self):
        self.assertEqual(rl.client_bucket("203.0.113.7"), "203.0.113.7")

    def test_ipv6_is_grouped_by_64(self):
        self.assertEqual(rl.client_bucket("2001:db8:1:2::7"), "2001:db8:1:2::/64")
        self.assertEqual(
            rl.client_bucket("2001:db8:1:2:ffff:ffff:ffff:ffff"), "2001:db8:1:2::/64"
        )
        self.assertNotEqual(
            rl.client_bucket("2001:db8:1:2::7"), rl.client_bucket("2001:db8:1:3::7")
        )

    def test_spellings_of_one_address_share_a_bucket(self):
        self.assertEqual(
            rl.client_bucket("2001:DB8:1:2:0:0:0:7"),
            rl.client_bucket("2001:db8:1:2::7"),
        )

    def test_mapped_addresses_are_ipv4(self):
        self.assertEqual(rl.client_bucket("::ffff:203.0.113.7"), "203.0.113.7")

    def test_scoped_and_non_addresses(self):
        self.assertEqual(rl.client_bucket("fe80::1%eth0"), "fe80::/64")
        self.assertEqual(rl.client_bucket("unknown"), "unknown")
        self.assertEqual(rl.client_bucket("testclient"), "testclient")

    def test_truncated_address(self):
        self.assertEqual(rl.truncated_address("203.0.113.77"), "203.0.113.0/24")
        self.assertEqual(rl.truncated_address("2001:db8:1:2::7"), "2001:db8:1::/48")
        self.assertEqual(rl.truncated_address("::ffff:203.0.113.77"), "203.0.113.0/24")
        self.assertEqual(rl.truncated_address("unknown"), "unknown")


class TestIPv6BucketsInTheMiddleware(unittest.IsolatedAsyncioTestCase):
    """An IPv6 client can't reset its budget by moving within its /64."""

    def setUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        rl.configure_policies(
            {"auth_strict": RatePolicy("auth_strict", limit=3, window_seconds=60)}
        )

    def tearDown(self):
        rl.reset_state()
        rl.reset_policies()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    def _app(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        async def login(request):
            return JSONResponse({})

        app = Starlette(routes=[Route("/user/login", login, methods=["POST"])])
        app.add_middleware(RateLimitMiddleware)
        return app

    async def _post(self, app, peer, forwarded=None):
        headers = {"X-Forwarded-For": forwarded} if forwarded else {}
        async with AsyncClient(
            transport=ASGITransport(app=app, client=(peer, 4000)),
            base_url="http://localhost",
            headers=headers,
        ) as ac:
            resp = await ac.post("/user/login", json={"username": "a", "password": "b"})
        return resp.status_code

    async def test_direct_peers_in_one_64_share_a_budget(self):
        app = self._app()
        codes = [
            await self._post(app, "2001:db8:1:2::{:x}".format(i + 1)) for i in range(5)
        ]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        # Another /64 has a budget of its own.
        self.assertEqual(await self._post(app, "2001:db8:1:3::1"), 200)

    async def test_forwarded_clients_in_one_64_share_a_budget(self):
        app = self._app()
        codes = [
            await self._post(app, "::1", "2001:db8:7:8:{:x}::1".format(i + 1))
            for i in range(5)
        ]
        self.assertEqual(codes, [200, 200, 200, 429, 429])

    async def test_ipv4_clients_are_still_per_address(self):
        app = self._app()
        codes = [
            await self._post(app, "127.0.0.1", "203.0.113.{}".format(i))
            for i in range(5)
        ]
        self.assertEqual(codes, [200] * 5)

    async def test_a_mapped_peer_shares_its_ipv4_budget(self):
        app = self._app()
        codes = []
        for peer in ("203.0.113.9", "::ffff:203.0.113.9") * 2:
            codes.append(await self._post(app, peer))
        self.assertEqual(codes, [200, 200, 200, 429])


class TestRatePolicyWindows(unittest.IsolatedAsyncioTestCase):
    """Window accounting on the local (no-Redis) backend."""

    def setUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"

    def tearDown(self):
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    async def test_allows_up_to_the_limit_then_rejects(self):
        policy = RatePolicy("t", limit=3, window_seconds=60)
        for i in range(3):
            decision = await rl.check_rate_limit("k", policy)
            self.assertTrue(decision.allowed, f"request {i} should pass")
            self.assertEqual(decision.remaining, 3 - (i + 1))
        blocked = await rl.check_rate_limit("k", policy)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.remaining, 0)
        self.assertGreaterEqual(blocked.retry_after, 1)
        self.assertEqual(blocked.headers["Retry-After"], str(blocked.retry_after))

    async def test_keys_are_independent(self):
        policy = RatePolicy("t", limit=1, window_seconds=60)
        self.assertTrue((await rl.check_rate_limit("a", policy)).allowed)
        self.assertFalse((await rl.check_rate_limit("a", policy)).allowed)
        # A different key has its own budget.
        self.assertTrue((await rl.check_rate_limit("b", policy)).allowed)

    async def test_policies_are_independent(self):
        one = RatePolicy("one", limit=1, window_seconds=60)
        two = RatePolicy("two", limit=1, window_seconds=60)
        self.assertTrue((await rl.check_rate_limit("k", one)).allowed)
        self.assertFalse((await rl.check_rate_limit("k", one)).allowed)
        self.assertTrue((await rl.check_rate_limit("k", two)).allowed)

    async def test_burst_window_rejects_before_the_main_limit(self):
        policy = RatePolicy(
            "t", limit=100, window_seconds=60, burst_limit=2, burst_window_seconds=10
        )
        self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)
        self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)
        blocked = await rl.check_rate_limit("k", policy)
        self.assertFalse(blocked.allowed, "burst cap should reject well under 100")

    async def test_window_expiry_frees_budget(self):
        policy = RatePolicy("t", limit=1, window_seconds=60)
        self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)
        self.assertFalse((await rl.check_rate_limit("k", policy)).allowed)
        # Advance the monotonic clock past the window rather than sleeping.
        real_monotonic = rl.time.monotonic
        with patch.object(rl.time, "monotonic", lambda: real_monotonic() + 61):
            self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)

    async def test_disabled_limiter_always_allows(self):
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "0"
        policy = RatePolicy("t", limit=1, window_seconds=60)
        for _ in range(5):
            self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)

    async def test_redis_failure_falls_back_to_local_not_open(self):
        # An attacker who can break Redis must not thereby switch limiting off.
        class BrokenRedis:
            async def eval(self, *a, **kw):
                raise RuntimeError("redis is down")

        policy = RatePolicy("t", limit=2, window_seconds=60)
        with patch.object(rl, "_redis_client", lambda: BrokenRedis()):
            self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)
            self.assertTrue((await rl.check_rate_limit("k", policy)).allowed)
            blocked = await rl.check_rate_limit("k", policy)
        self.assertFalse(blocked.allowed, "must fall back to local, not fail open")

    async def test_local_buckets_do_not_grow_without_bound(self):
        # Buckets are keyed by attacker-controlled values, so aged-out keys
        # must be reclaimed or the limiter is itself a memory-exhaustion vector.
        policy = RatePolicy("t", limit=5, window_seconds=1)
        for i in range(50):
            await rl.check_rate_limit(f"key-{i}", policy)
        self.assertGreater(len(rl._local_buckets), 0)
        real_monotonic = rl.time.monotonic
        with patch.object(rl.time, "monotonic", lambda: real_monotonic() + 300):
            await rl.check_rate_limit("trigger-sweep", policy)
        self.assertLessEqual(
            len(rl._local_buckets), 1, "aged buckets should have been swept"
        )


class _FakeRedis:
    """Minimal stand-in implementing just the two calls the limiter makes.

    The Redis path is what runs in cluster mode, so leaving it untested means
    the shared-counter branch — the one that matters when there is more than
    one worker — is never exercised.
    """

    def __init__(self):
        self.counters = {}
        self.expiries = {}
        self.evals = 0

    async def eval(self, script, numkeys, key, ttl_ms):
        self.evals += 1
        current = self.counters.get(key, 0) + 1
        self.counters[key] = current
        if current == 1:
            self.expiries[key] = int(ttl_ms)
        return [current, self.expiries.get(key, 0)]

    async def get(self, key):
        value = self.counters.get(key)
        return str(value).encode() if value is not None else None


class TestRedisBackend(unittest.IsolatedAsyncioTestCase):
    """The shared-counter path used when cluster mode is on."""

    def setUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        self.redis = _FakeRedis()

    def tearDown(self):
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    async def test_redis_backend_enforces_the_same_limit_as_local(self):
        policy = RatePolicy("t", limit=3, window_seconds=60)
        with patch.object(rl, "_redis_client", lambda: self.redis):
            redis_allowed = 0
            for _ in range(6):
                if (await rl.check_rate_limit("k", policy)).allowed:
                    redis_allowed += 1
        rl.reset_state()
        local_allowed = 0
        for _ in range(6):
            if (await rl.check_rate_limit("k", policy)).allowed:
                local_allowed += 1
        self.assertEqual(redis_allowed, 3)
        self.assertEqual(
            redis_allowed,
            local_allowed,
            "backends must enforce the same limit or behaviour changes with deployment",
        )

    async def test_redis_backend_is_actually_used_when_available(self):
        policy = RatePolicy("t", limit=5, window_seconds=60)
        with patch.object(rl, "_redis_client", lambda: self.redis):
            await rl.check_rate_limit("k", policy)
        self.assertGreater(self.redis.evals, 0, "Redis path was never taken")
        self.assertEqual(rl._local_buckets, {}, "should not double-count locally")

    async def test_redis_sets_a_ttl_so_counters_cannot_stick(self):
        policy = RatePolicy("t", limit=5, window_seconds=30)
        with patch.object(rl, "_redis_client", lambda: self.redis):
            await rl.check_rate_limit("k", policy)
        self.assertEqual(list(self.redis.expiries.values()), [30_000])

    async def test_peek_reads_through_redis(self):
        policy = RatePolicy("t", limit=5, window_seconds=60)
        with patch.object(rl, "_redis_client", lambda: self.redis):
            await rl.check_rate_limit("k", policy)
            await rl.check_rate_limit("k", policy)
            self.assertEqual(await rl.peek_rate_limit("k", policy), 2)
            self.assertFalse(await rl.over_limit("k", policy))


class TestTierResolution(unittest.TestCase):
    """The route table decides what is protected; assert the important rows."""

    def test_credential_surfaces_are_auth_strict(self):
        for method, path in (
            ("POST", "/user/login"),
            ("POST", "/user/login/2fa"),
            ("POST", "/oauth/authorize/login"),
            ("POST", "/oauth/authorize/2fa"),
            ("POST", "/oauth/token"),
            ("POST", "/user/password/reset/confirm"),
        ):
            self.assertEqual(resolve_tier(method, path), "auth_strict", path)

    def test_mail_sending_surfaces_are_tighter(self):
        for path in ("/user/register", "/user/password/reset/request"):
            self.assertEqual(resolve_tier("POST", path), "auth_email", path)

    def test_health_probes_are_exempt(self):
        for path in ("/health", "/healthz", "/readyz", "/favicon.ico"):
            self.assertIsNone(resolve_tier("GET", path), path)

    def test_static_and_media_get_the_asset_tier(self):
        # A feed page issues one request per post image and per avatar. On the
        # ordinary read budget that bursts straight into 429s and the page
        # renders with broken images — the limiter DoSing its own users.
        for path in ("/static/js/app.js", "/uploads/global/avatar.jpg"):
            self.assertEqual(resolve_tier("GET", path), "asset", path)
        asset = rl.get_policy("asset")
        read = rl.get_policy("read")
        self.assertGreater(asset.burst_limit, read.burst_limit)
        self.assertGreater(asset.limit, read.limit)

    def test_media_prefix_follows_the_storage_url_setting(self):
        with patch.dict(os.environ, {"TXWTF_STORAGE_URL": "/media"}):
            self.assertEqual(resolve_tier("GET", "/media/pic.png"), "asset")
            # The default prefix is no longer special once reconfigured.
            self.assertEqual(resolve_tier("GET", "/uploads/pic.png"), "read")

    def test_unmatched_routes_get_a_default_by_method(self):
        # A newly added route is protected without anyone editing the table.
        self.assertEqual(resolve_tier("GET", "/brand/new/thing"), "read")
        self.assertEqual(resolve_tier("POST", "/brand/new/thing"), "write")
        self.assertEqual(resolve_tier("DELETE", "/brand/new/thing"), "write")

    def test_expensive_routes_are_classified(self):
        self.assertEqual(resolve_tier("POST", "/social/posts"), "expensive")
        self.assertEqual(resolve_tier("POST", "/webhooks/square"), "expensive")
        # Search has its own tier: it is costly per query but is driven by a
        # debounced typeahead, so it needs burst headroom the others don't.
        self.assertEqual(resolve_tier("GET", "/search"), "search")

    def test_federation_is_its_own_tier(self):
        self.assertEqual(resolve_tier("POST", "/federation/inbox"), "federation_s2s")


class TestRouteTableMatchesTheRealApp(unittest.IsolatedAsyncioTestCase):
    """The rule table is only protection if its patterns hit live routes.

    Asserting resolve_tier() against hand-written path strings validates the
    regexes against themselves. These tests drive them from the app's own
    route table instead, which is what catches a rule that silently matches
    nothing (leaving a mail-sending endpoint on the generic write budget).
    """

    async def asyncSetUp(self):
        await reset_test_database()
        from txwtf.api import create_app

        self._paths = sorted(create_app().openapi()["paths"].keys())

    def test_every_rule_matches_at_least_one_live_route(self):
        from txwtf.api.ratelimit import _RULES

        dead = [
            pattern.pattern
            for pattern, _tier, _methods in _RULES
            if not any(pattern.search(p) for p in self._paths)
        ]
        self.assertEqual(dead, [], f"rules matching no live route: {dead}")

    def test_mail_sending_routes_are_on_the_email_budget(self):
        # Each of these sends real mail; landing on the generic write tier
        # would be a 24x gap on exactly the abuse class auth_email exists for.
        for path in ("/email/verify/send", "/email/test/send", "/email/test/smtp"):
            self.assertIn(path, self._paths, f"{path} moved; update the rules")
            self.assertEqual(resolve_tier("POST", path), "auth_email", path)

    def test_code_verification_is_as_tight_as_reset_confirm(self):
        # A 6-digit code deserves the same cap as the reset code it mirrors.
        self.assertEqual(resolve_tier("POST", "/email/verify"), "auth_strict")

    def test_image_and_blob_gets_are_assets(self):
        for path in (
            "/social/emojis/12/image",
            "/site/logo/file",
            "/site/login-hero/file",
            "/media/encrypted/abc",
            "/federation/media/blob/xyz",
        ):
            self.assertEqual(resolve_tier("GET", path), "asset", path)

    def test_webfinger_rule_is_anchored_to_the_real_path(self):
        self.assertIn("/.well-known/webfinger", self._paths)
        self.assertEqual(resolve_tier("GET", "/.well-known/webfinger"), "read")


class TestInteractiveSurfacesAreNotStarved(unittest.TestCase):
    """Tiers that would throttle ordinary single-user interaction."""

    def test_search_has_burst_headroom_for_debounced_typeahead(self):
        # The search box is a 300ms-debounced typeahead: a few requests per
        # second while someone types. A flat 30/min would 429 the search box
        # after ~15 seconds of cumulative typing.
        self.assertEqual(resolve_tier("GET", "/search/search"), "search")
        policy = rl.get_policy("search")
        self.assertIsNotNone(policy.burst_limit)
        self.assertGreaterEqual(policy.limit, 120)

    def test_mail_reads_are_not_on_the_expensive_budget(self):
        # Opening messages is ordinary browsing; the cost is SMTP/IMAP writes.
        self.assertEqual(resolve_tier("GET", "/mail/folders"), "read")
        self.assertEqual(resolve_tier("POST", "/mail/1/send"), "expensive")

    def test_prekey_bundle_fetches_are_not_on_the_expensive_budget(self):
        # Called once per group member in a loop; a hard 30/min stop made
        # sending the first encrypted message to a large group fail outright.
        self.assertEqual(resolve_tier("GET", "/e2ee/keys/someone"), "read")

    def test_expensive_tier_has_a_burst_allowance(self):
        self.assertIsNotNone(rl.get_policy("expensive").burst_limit)


class TestMiddlewareBodyHandling(unittest.IsolatedAsyncioTestCase):
    """The middleware reads auth request bodies; it must not eat them."""

    def setUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"

    def tearDown(self):
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    def _app(self, status: int = 200):
        # Mount the middleware on a tiny app whose handler echoes the body, so
        # a consumed request stream shows up immediately. ``status`` lets a
        # test simulate an authentication failure.
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        async def login(request):
            try:
                payload = await request.json()
            except Exception:
                payload = None
            return JSONResponse({"seen": payload}, status_code=status)

        async def reset(request):
            return JSONResponse({}, status_code=status)

        app = Starlette(
            routes=[
                Route("/user/login", login, methods=["POST"]),
                Route("/user/login/2fa", login, methods=["POST"]),
                Route("/user/password/reset/request", reset, methods=["POST"]),
            ]
        )
        app.add_middleware(RateLimitMiddleware)
        return app

    async def test_handler_still_receives_the_body(self):
        # Regression guard: identifying the targeted account means reading the
        # body in middleware. Done naively the route handler downstream sees an
        # empty stream and every login breaks.
        async with get_client(self._app()) as ac:
            resp = await ac.post(
                "/user/login", json={"username": "alice", "password": "hunter2"}
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            resp.json()["seen"], {"username": "alice", "password": "hunter2"}
        )

    async def test_rate_limit_headers_are_advertised(self):
        async with get_client(self._app()) as ac:
            resp = await ac.post("/user/login", json={"username": "a", "password": "b"})
        self.assertIn("x-ratelimit-limit", {k.lower() for k in resp.headers})
        self.assertIn("x-ratelimit-remaining", {k.lower() for k in resp.headers})

    async def _flood(self, app, *, body, headers=None, content_type=None, n=40):
        """Send n requests from n DIFFERENT client addresses; count successes."""
        reached = 0
        for i in range(n):
            hdrs = dict(headers or {})
            hdrs["X-Forwarded-For"] = f"203.0.113.{i % 250}"
            if content_type:
                hdrs["Content-Type"] = content_type
            async with get_client(app, headers=hdrs) as ac:
                resp = await ac.post("/user/login", content=body)
            if resp.status_code != 429:
                reached += 1
        return reached

    async def test_content_type_case_cannot_bypass_the_account_budget(self):
        # Media types are case-insensitive and the handler parses them that
        # way, so a byte-exact comparison in the limiter means one character of
        # header case buys unlimited credential stuffing against one account.
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=5, window_seconds=60
                )
            }
        )
        try:
            body = b'{"username":"victim","password":"guess"}'
            for content_type in (
                "application/json",
                "application/JSON",
                "Application/Json",
                "application/vnd.txwtf+json",
            ):
                rl.reset_state()
                reached = await self._flood(
                    self._app(status=401), body=body, content_type=content_type
                )
                self.assertLessEqual(
                    reached, 6, f"{content_type} bypassed the per-account budget"
                )
        finally:
            rl.reset_policies()

    async def test_oversized_body_cannot_bypass_the_account_budget(self):
        # JSON ignores insignificant whitespace, so padding past the parse cap
        # produces the same login attempt while skipping identifier extraction.
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=5, window_seconds=60
                )
            }
        )
        try:
            padding = b" " * (70 * 1024)
            body = b'{"username":"victim",' + padding + b'"password":"guess"}'
            reached = await self._flood(
                self._app(status=401), body=body, content_type="application/json"
            )
            self.assertLessEqual(
                reached, 6, "padded body bypassed the per-account budget"
            )
        finally:
            rl.reset_policies()

    async def test_injected_field_cannot_shadow_the_real_identifier(self):
        # The reset models bind `email` only and ignore extras, so charging the
        # FIRST field from a precedence list lets an attacker add a junk
        # `username` to redirect the charge to a fresh bucket each request.
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=5, window_seconds=60
                )
            }
        )
        try:
            app = self._app(status=400)
            reached = 0
            for i in range(30):
                async with get_client(
                    app, headers={"X-Forwarded-For": f"203.0.113.{i % 250}"}
                ) as ac:
                    resp = await ac.post(
                        "/user/password/reset/request",
                        json={
                            "username": f"throwaway-{i}",
                            "email": "victim@example.com",
                        },
                    )
                if resp.status_code != 429:
                    reached += 1
        finally:
            rl.reset_policies()
        self.assertLessEqual(
            reached, 6, "injected username shadowed the targeted email"
        )

    async def test_successful_logins_do_not_consume_the_account_budget(self):
        # The per-account budget must not become an account-lockout weapon: a
        # legitimate owner signing in repeatedly should never be throttled by
        # it, and an attacker must not be able to spend it on their behalf.
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=3, window_seconds=60
                )
            }
        )
        try:
            app = self._app(status=200)  # every attempt "succeeds"
            codes = []
            for i in range(10):
                async with get_client(
                    app, headers={"X-Forwarded-For": f"203.0.113.{i % 250}"}
                ) as ac:
                    resp = await ac.post(
                        "/user/login", json={"username": "owner", "password": "right"}
                    )
                codes.append(resp.status_code)
        finally:
            rl.reset_policies()
        self.assertNotIn(429, codes, "successful logins consumed the account budget")

    async def test_failed_logins_do_consume_the_account_budget(self):
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=3, window_seconds=60
                )
            }
        )
        try:
            reached = await self._flood(
                self._app(status=401),
                body=b'{"username":"victim","password":"guess"}',
                content_type="application/json",
                n=12,
            )
        finally:
            rl.reset_policies()
        self.assertLessEqual(reached, 4, "failed attempts were not counted")

    async def test_failed_second_factor_attempts_consume_the_challenge_budget(self):
        # /user/login/2fa carries no username. The challenge handle stands in
        # for the account (one challenge == one password-verified login for
        # one user), so wrong-code attempts against a single challenge from
        # many addresses are still capped by the per-account budget.
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=3, window_seconds=60
                )
            }
        )
        try:
            app = self._app(status=400)
            reached = 0
            for i in range(12):
                async with get_client(
                    app, headers={"X-Forwarded-For": f"203.0.113.{i % 250}"}
                ) as ac:
                    resp = await ac.post(
                        "/user/login/2fa",
                        json={"challenge": "one-challenge-handle", "code": "000000"},
                    )
                if resp.status_code != 429:
                    reached += 1
        finally:
            rl.reset_policies()
        self.assertLessEqual(reached, 4, "wrong-code attempts were not counted")

    async def test_successful_second_factor_does_not_consume_the_budget(self):
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=3, window_seconds=60
                )
            }
        )
        try:
            app = self._app(status=200)
            codes = []
            for i in range(10):
                async with get_client(
                    app, headers={"X-Forwarded-For": f"203.0.113.{i % 250}"}
                ) as ac:
                    resp = await ac.post(
                        "/user/login/2fa",
                        json={"challenge": "one-challenge-handle", "code": "123456"},
                    )
                codes.append(resp.status_code)
        finally:
            rl.reset_policies()
        self.assertNotIn(429, codes, "successful 2FA consumed the account budget")

    async def test_single_address_cannot_lock_an_account_out(self):
        # The identifier budget is deliberately well above the per-IP budget,
        # so one host - itself capped - cannot saturate a victim's account
        # budget and deny them login.
        ip_policy = rl.get_policy("auth_strict")
        id_policy = rl.get_policy("auth_identifier")
        self.assertGreater(
            id_policy.limit,
            ip_policy.limit,
            "one address could exhaust a victim's account budget alone",
        )

    async def test_same_account_is_throttled_across_different_ips(self):
        # Credential stuffing runs from a botnet, so a purely per-IP limit is
        # useless: every request still targets ONE account, and that budget is
        # what has to stop it. Attempts must FAIL to be counted (see
        # test_successful_logins_do_not_consume_the_account_budget).
        rl.configure_policies(
            {
                "auth_identifier": RatePolicy(
                    "auth_identifier", limit=3, window_seconds=60
                )
            }
        )
        try:
            app = self._app(status=401)
            codes = []
            for i in range(8):
                # A different (trusted-proxy-forwarded) client IP every time.
                async with get_client(
                    app, headers={"X-Forwarded-For": f"203.0.113.{i}"}
                ) as ac:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": "victim", "password": "guess"},
                    )
                codes.append(resp.status_code)
        finally:
            rl.reset_policies()
        self.assertIn(429, codes, f"per-account budget never engaged: {codes}")

    async def test_different_accounts_from_one_ip_share_the_ip_budget(self):
        rl.configure_policies(
            {"auth_strict": RatePolicy("auth_strict", limit=3, window_seconds=60)}
        )
        try:
            app = self._app()
            codes = []
            async with get_client(app) as ac:
                for i in range(6):
                    resp = await ac.post(
                        "/user/login",
                        json={"username": f"user{i}", "password": "x"},
                    )
                    codes.append(resp.status_code)
        finally:
            rl.reset_policies()
        self.assertIn(429, codes, f"per-IP budget never engaged: {codes}")


class TestLoginEndpointThrottling(unittest.IsolatedAsyncioTestCase):
    """End-to-end against the real app."""

    def setUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"

    def tearDown(self):
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def test_login_flood_is_throttled_with_retry_after(self):
        rl.configure_policies(
            {"auth_strict": RatePolicy("auth_strict", limit=4, window_seconds=60)}
        )
        try:
            async with LifespanManager(self._app, startup_timeout=30) as m:
                async with get_client(m.app) as ac:
                    codes = []
                    for _ in range(8):
                        resp = await ac.post(
                            "/user/login",
                            json={"username": "nobody", "password": "wrong"},
                        )
                        codes.append(resp.status_code)
                        last = resp
        finally:
            rl.reset_policies()
        self.assertIn(429, codes, f"login flood was never throttled: {codes}")
        self.assertEqual(last.status_code, 429)
        self.assertIn("retry-after", {k.lower() for k in last.headers})
        self.assertIn("retry_after", last.json())

    async def test_health_endpoint_is_never_throttled(self):
        rl.configure_policies({"read": RatePolicy("read", limit=2, window_seconds=60)})
        try:
            async with LifespanManager(self._app, startup_timeout=30) as m:
                async with get_client(m.app) as ac:
                    codes = [(await ac.get("/health")).status_code for _ in range(6)]
        finally:
            rl.reset_policies()
        self.assertNotIn(429, codes, "health probes must never be throttled")

    async def test_successful_login_still_works_under_the_limiter(self):
        # The whole feature is worthless if it breaks normal login.
        fake = gen_user()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                reg = await ac.post(
                    "/user/register",
                    json={
                        "username": fake.username,
                        "password": fake.password,
                        "verify_password": fake.password,
                        "name": fake.name,
                        "email": fake.email,
                        "add_user_to_default_group": True,
                    },
                )
                self.assertEqual(reg.status_code, 200, reg.text)
                login = await ac.post(
                    "/user/login",
                    json={"username": fake.username, "password": fake.password},
                )
        self.assertEqual(login.status_code, 200, login.text)
        self.assertTrue(login.json()["token"])


async def _noop(*args, **kwargs):
    return None


class _FakeWebSocket:
    """Just enough WebSocket surface for the admission guard."""

    def __init__(self, peer="203.0.113.5", forwarded=None):
        self.client = SimpleNamespace(host=peer)
        self.headers = {}
        if forwarded:
            self.headers["x-forwarded-for"] = forwarded
        self.closed_with = None

    async def close(self, code=1000, reason=""):
        self.closed_with = (code, reason)


class TestWebSocketAdmission(unittest.IsolatedAsyncioTestCase):
    """WebSockets bypass the HTTP middleware, so they need their own limits."""

    def setUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"

    def tearDown(self):
        rl.reset_state()
        rl.reset_policies()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    async def test_concurrent_connections_are_capped_per_client(self):
        held = []
        for _ in range(rl.WS_MAX_CONNECTIONS_PER_CLIENT):
            guard = WebSocketGuard(_FakeWebSocket())
            self.assertTrue(await guard.check_handshake())
            self.assertTrue(await guard.admit())
            held.append(guard)

        # One past the cap is refused, and told why.
        extra = WebSocketGuard(_FakeWebSocket())
        self.assertTrue(await extra.check_handshake())
        self.assertFalse(await extra.admit())
        self.assertIsNotNone(extra.websocket.closed_with)
        code, reason = extra.websocket.closed_with
        self.assertEqual(code, WS_CLOSE_RATE_LIMITED)
        self.assertIn("concurrent", reason.lower())

        # Closing one frees exactly one slot.
        held[0].release()
        recovered = WebSocketGuard(_FakeWebSocket())
        self.assertTrue(await recovered.check_handshake())
        self.assertTrue(await recovered.admit())

    async def test_a_rejected_connection_does_not_leak_a_slot(self):
        # The per-user cap is checked after the per-IP one, so a user-cap
        # rejection must give back the IP slot it already took -- otherwise a
        # rejected connection permanently consumes capacity.
        rl.configure_policies({})
        with patch.object(rl, "WS_MAX_CONNECTIONS_PER_USER", 1):
            first = WebSocketGuard(_FakeWebSocket())
            self.assertTrue(await first.admit(user_id=7))
            before = rl.gauge_value("wsconn:ip:203.0.113.5")

            blocked = WebSocketGuard(_FakeWebSocket())
            self.assertFalse(await blocked.admit(user_id=7))
            after = rl.gauge_value("wsconn:ip:203.0.113.5")

        self.assertEqual(after, before, "rejected connection leaked an IP slot")

    async def test_one_account_cannot_evade_the_cap_by_moving_address(self):
        with patch.object(rl, "WS_MAX_CONNECTIONS_PER_USER", 3):
            allowed = 0
            for i in range(8):
                guard = WebSocketGuard(_FakeWebSocket(peer=f"203.0.113.{i}"))
                if await guard.admit(user_id=42):
                    allowed += 1
        self.assertEqual(allowed, 3, "per-user cap did not bind across addresses")

    async def test_authenticated_users_share_an_address_without_starving(self):
        # Everyone in an office / on carrier-grade NAT presents ONE address.
        # Keying the connection cap on the address would give the whole
        # building 10 sockets between them, which is a denial of service
        # against ordinary users rather than a defence. Authenticated
        # connections are bounded by their user instead.
        shared = "203.0.113.50"
        admitted = 0
        for user_id in range(1, 31):  # 30 distinct users, one socket each
            guard = WebSocketGuard(_FakeWebSocket(peer=shared))
            if await guard.admit(user_id=user_id):
                admitted += 1
        self.assertEqual(
            admitted, 30, "users behind a shared address starved each other"
        )

    async def test_anonymous_connections_still_use_the_address_cap(self):
        # With no better identity available, anonymous sockets keep the
        # per-address bound.
        admitted = 0
        for _ in range(rl.WS_MAX_CONNECTIONS_PER_CLIENT + 5):
            guard = WebSocketGuard(_FakeWebSocket(peer="203.0.113.60"))
            if await guard.admit(user_id=None):
                admitted += 1
        self.assertEqual(admitted, rl.WS_MAX_CONNECTIONS_PER_CLIENT)

    async def test_handshake_burst_allows_reaching_the_connection_cap(self):
        # Regression guard: if the handshake burst is at or below the
        # concurrency cap, it becomes the binding constraint and a legitimate
        # client (several browser tabs) is rejected before ever reaching the
        # number of connections it is actually allowed to hold.
        connect = rl.get_policy("ws_connect")
        self.assertGreater(
            connect.burst_limit,
            rl.WS_MAX_CONNECTIONS_PER_CLIENT,
            "handshake burst would reject a client below its connection cap",
        )

    async def test_handshake_churn_is_rate_limited(self):
        # Connecting is not free even if the socket is dropped immediately: it
        # costs a JWT decode, a DB session and a permission lookup.
        rl.configure_policies(
            {"ws_connect": RatePolicy("ws_connect", limit=3, window_seconds=60)}
        )
        results = []
        for _ in range(6):
            guard = WebSocketGuard(_FakeWebSocket())
            results.append(await guard.check_handshake())
            guard.release()
        self.assertEqual(results.count(True), 3)
        self.assertIn(False, results)

    async def test_the_connection_cap_covers_a_whole_v6_64(self):
        held = []
        for i in range(rl.WS_MAX_CONNECTIONS_PER_CLIENT):
            guard = WebSocketGuard(
                _FakeWebSocket(peer="2001:db8:4:5::{:x}".format(i + 1))
            )
            self.assertTrue(await guard.admit())
            held.append(guard)
        # A fresh address in the same /64 is the same client.
        extra = WebSocketGuard(_FakeWebSocket(peer="2001:db8:4:5:ffff::1"))
        self.assertFalse(await extra.admit())
        # One in another /64 is not.
        other = WebSocketGuard(_FakeWebSocket(peer="2001:db8:4:6::1"))
        self.assertTrue(await other.admit())
        other.release()
        for guard in held:
            guard.release()
        self.assertEqual(rl._gauges, {})

    async def test_v6_handshake_churn_is_limited_across_the_64(self):
        rl.configure_policies(
            {"ws_connect": RatePolicy("ws_connect", limit=3, window_seconds=60)}
        )
        results = []
        for i in range(6):
            guard = WebSocketGuard(
                _FakeWebSocket(peer="2001:db8:4:7::{:x}".format(i + 1))
            )
            results.append(await guard.check_handshake())
            guard.release()
        self.assertEqual(results, [True, True, True, False, False, False])

    async def test_v6_message_budget_is_shared_across_the_64(self):
        rl.configure_policies(
            {"ws_message": RatePolicy("ws_message", limit=4, window_seconds=60)}
        )
        accepted = 0
        for i in range(8):
            guard = WebSocketGuard(
                _FakeWebSocket(peer="2001:db8:4:8::{:x}".format(i + 1))
            )
            self.assertTrue(await guard.admit())
            if await guard.check_message():
                accepted += 1
            guard.release()
        self.assertEqual(accepted, 4)

    async def test_message_flooding_closes_the_socket(self):
        rl.configure_policies(
            {"ws_message": RatePolicy("ws_message", limit=4, window_seconds=60)}
        )
        guard = WebSocketGuard(_FakeWebSocket())
        self.assertTrue(await guard.admit())
        accepted = 0
        for _ in range(10):
            if not await guard.check_message():
                break
            accepted += 1
        self.assertEqual(accepted, 4)
        self.assertIsNotNone(guard.websocket.closed_with)
        self.assertEqual(guard.websocket.closed_with[0], WS_CLOSE_RATE_LIMITED)

    async def test_release_is_idempotent(self):
        guard = WebSocketGuard(_FakeWebSocket())
        self.assertTrue(await guard.admit(user_id=1))
        guard.release()
        guard.release()  # a second release must not push the gauge negative
        self.assertEqual(rl.gauge_value("wsconn:ip:203.0.113.5"), 0)
        self.assertEqual(rl.gauge_value("wsconn:user:1"), 0)

    async def test_gauge_keys_are_reclaimed(self):
        # Keyed by client address, so leaving a zero entry per address ever
        # seen would be an unbounded memory vector.
        for i in range(50):
            guard = WebSocketGuard(_FakeWebSocket(peer=f"198.51.100.{i}"))
            self.assertTrue(await guard.admit())
            guard.release()
        self.assertEqual(rl._gauges, {})

    async def test_websocket_identity_uses_trusted_proxy_rules(self):
        # Same forgery protection as HTTP: an untrusted peer's forwarded
        # header is ignored, a trusted proxy's is walked right-to-left.
        direct = _FakeWebSocket(peer="203.0.113.9", forwarded="1.2.3.4")
        self.assertEqual(websocket_identity(direct), "203.0.113.9")
        proxied = _FakeWebSocket(peer="172.17.0.1", forwarded="1.2.3.4, 203.0.113.9")
        self.assertEqual(websocket_identity(proxied), "203.0.113.9")

    async def test_initial_channel_set_is_bounded(self):
        # stream_events() spawns one asyncio task per subscribed channel, and
        # the allow-list contains a wildcard (events.user.*.status) matching
        # unboundedly many channels. MAX_STATUS_SUBSCRIPTIONS only guards the
        # subscribe MESSAGE path, so without a connect-time cap a single
        # connection could request thousands of channels in the query string.
        from txwtf.api.websocket import (
            ConnectionManager,
            filter_channels,
            get_allowed_channels,
        )

        allowed = get_allowed_channels(user_id=42, user_permissions=set())
        requested = {f"events.user.{i}.status" for i in range(5000)}
        passed = filter_channels(requested, allowed)

        # The filter itself accepts them all -- that is the vector.
        self.assertGreater(len(passed), ConnectionManager.MAX_CHANNELS)
        # ...so the endpoint must refuse the connection rather than spawn one
        # task per channel. (The endpoint check is len(subscribed) > MAX.)
        self.assertLessEqual(
            ConnectionManager.MAX_CHANNELS,
            ConnectionManager.MAX_STATUS_SUBSCRIPTIONS,
            "connect-time cap must not exceed the subscribe-path cap",
        )

    async def test_duplicate_subscribe_does_not_spawn_another_task(self):
        # add_channel's return value gates asyncio.create_task(stream_channel).
        # Returning True for an already-held channel let a client spawn a task
        # per repeated subscribe -- and those tasks outlived the connection.
        from txwtf.api.websocket import ConnectionManager

        mgr = ConnectionManager()
        ws = _FakeWebSocket()
        ws.accept = _noop
        ws.client_state = None
        mgr.active_connections[ws] = {
            "channels": {"events.public"},
            "user_id": None,
            "status_subscriptions": set(),
        }
        self.assertFalse(
            await mgr.add_channel(ws, "events.public"),
            "re-subscribing to a held channel must not spawn another task",
        )
        self.assertTrue(await mgr.add_channel(ws, "events.market.prices"))

    async def test_subscribe_cannot_grow_past_the_channel_cap(self):
        # The connect-time cap is a one-shot gate; without a check here a
        # connection could grow past MAX_CHANNELS forever via subscribe.
        from txwtf.api.websocket import ConnectionManager

        mgr = ConnectionManager()
        ws = _FakeWebSocket()
        mgr.active_connections[ws] = {
            "channels": {f"events.c{i}" for i in range(ConnectionManager.MAX_CHANNELS)},
            "user_id": None,
            "status_subscriptions": set(),
        }
        self.assertFalse(await mgr.add_channel(ws, "events.one.more"))

    async def test_status_channel_regex_matches_what_the_allow_list_grants(self):
        # get_allowed_channels grants events.user.*.status, which
        # filter_channels expands to [^.]+ -- so a narrower \\d+ here would let
        # non-numeric segments through the allow-list without counting against
        # MAX_STATUS_SUBSCRIPTIONS.
        from txwtf.api.websocket import ConnectionManager, filter_channels

        mgr = ConnectionManager()
        allowed = {"events.user.*.status"}
        for segment in ("42", "abc", "a-b"):
            channel = f"events.user.{segment}.status"
            self.assertTrue(
                filter_channels({channel}, allowed), f"{channel} not allowed?"
            )
            self.assertTrue(
                mgr._is_status_channel(channel),
                f"{channel} passes the allow-list but is not counted as status",
            )

    async def test_disabled_limiter_admits_everything(self):
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "0"
        for _ in range(rl.WS_MAX_CONNECTIONS_PER_CLIENT + 5):
            guard = WebSocketGuard(_FakeWebSocket())
            self.assertTrue(await guard.check_handshake())
            self.assertTrue(await guard.admit())


class TestLoginHardening(unittest.IsolatedAsyncioTestCase):
    """execute_login fixes that rate limiting alone would not address."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def _register(self, ac):
        fake = gen_user()
        resp = await ac.post(
            "/user/register",
            json={
                "username": fake.username,
                "password": fake.password,
                "verify_password": fake.password,
                "name": fake.name,
                "email": fake.email,
                "add_user_to_default_group": True,
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return fake

    async def test_unknown_username_still_pays_the_hash(self):
        # The password hash is deliberately expensive, so returning early for
        # an unknown username makes "no such user" answer in microseconds while
        # a real one takes ~100ms -- a username-enumeration oracle. Assert the
        # decoy hash is actually verified rather than timing the two paths,
        # which would be flaky on shared CI.
        from txwtf.core import execute_login
        from txwtf.core.db import get_engine, get_session
        from txwtf.core.errors import LoginError

        calls = []
        real_check = txwtf_core.check_password_hash

        def counting_check(stored, supplied):
            calls.append(stored)
            return real_check(stored, supplied)

        engine = get_engine(_test_db_url())
        try:
            async with LifespanManager(self._app, startup_timeout=30) as m:
                async with get_client(m.app) as ac:
                    fake = await self._register(ac)
            with patch.object(txwtf_core, "check_password_hash", counting_check):
                async with get_session(engine) as session:
                    with self.assertRaises(LoginError):
                        await execute_login(
                            session, "no-such-user-at-all", "x", "secret", "HS256"
                        )
                    unknown_calls = len(calls)
                    with self.assertRaises(LoginError):
                        await execute_login(
                            session, fake.username, "wrong-password", "secret", "HS256"
                        )
                    known_calls = len(calls) - unknown_calls
        finally:
            await engine.dispose()

        self.assertEqual(
            unknown_calls, 1, "unknown username skipped the hash (timing oracle)"
        )
        self.assertEqual(known_calls, 1)

    async def test_password_hash_runs_off_the_event_loop(self):
        # ~100ms of pure CPU with no await point blocks every other request on
        # the worker. Assert it is dispatched to a thread.
        from txwtf.core import execute_login
        from txwtf.core.db import get_engine, get_session
        from txwtf.core.errors import LoginError

        seen = {"threaded": False}
        real_run_sync = anyio.to_thread.run_sync

        async def spy(func, *args, **kwargs):
            if getattr(func, "__name__", "") == "check_password_hash":
                seen["threaded"] = True
            return await real_run_sync(func, *args, **kwargs)

        engine = get_engine(_test_db_url())
        try:
            with patch.object(anyio.to_thread, "run_sync", spy):
                async with get_session(engine) as session:
                    with self.assertRaises(LoginError):
                        await execute_login(
                            session, "nobody-here", "x", "secret", "HS256"
                        )
        finally:
            await engine.dispose()

        self.assertTrue(
            seen["threaded"], "password hashing ran inline on the event loop"
        )


if __name__ == "__main__":
    unittest.main()
