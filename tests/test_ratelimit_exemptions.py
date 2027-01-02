"""
Tests for the rate-limit client exemption.

Added for the OpenID conformance suite, which issues far more than
``auth_strict``'s 10 requests a minute against /oauth/token. Raising that
limit globally would permanently widen the credential-stuffing budget for
everyone; exempting the one address running the suite does not.

Because this is a security control with an off switch, the tests are mostly
about the switch being off: absent or malformed configuration must not exempt
anybody, and an entry must not match by prefix or substring.
"""

import unittest
from unittest import mock

from txwtf.core import ratelimit as rl


class TestExemptIdentities(unittest.TestCase):
    def _with(self, value):
        return mock.patch.dict("os.environ", {"TXWTF_RATE_LIMIT_EXEMPT_IPS": value})

    def test_unset_exempts_nobody(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("TXWTF_RATE_LIMIT_EXEMPT_IPS", None)
            self.assertEqual(rl.exempt_identities(), frozenset())

    def test_empty_exempts_nobody(self):
        with self._with(""):
            self.assertEqual(rl.exempt_identities(), frozenset())

    def test_whitespace_only_exempts_nobody(self):
        # A config file with a blank value must not silently exempt "".
        with self._with("   ,  , "):
            self.assertEqual(rl.exempt_identities(), frozenset())

    def test_single_address(self):
        with self._with("203.0.113.7"):
            self.assertEqual(rl.exempt_identities(), frozenset({"203.0.113.7"}))

    def test_several_addresses_with_untidy_spacing(self):
        with self._with(" 203.0.113.7 , 198.51.100.9,2001:db8::1 "):
            self.assertEqual(
                rl.exempt_identities(),
                frozenset({"203.0.113.7", "198.51.100.9", "2001:db8::1"}),
            )

    def test_matching_is_exact_not_prefix(self):
        # "203.0.113.7" must not exempt "203.0.113.70" -- a prefix match here
        # would hand a whole neighbouring range a free pass.
        with self._with("203.0.113.7"):
            exempt = rl.exempt_identities()
            self.assertIn("203.0.113.7", exempt)
            self.assertNotIn("203.0.113.70", exempt)
            self.assertNotIn("1.203.0.113.7", exempt)


class TestIsExempt(unittest.TestCase):
    """Addresses match exactly; CIDR entries match what they contain."""

    def _with(self, value):
        return mock.patch.dict("os.environ", {"TXWTF_RATE_LIMIT_EXEMPT_IPS": value})

    def test_nothing_configured_exempts_nobody(self):
        with self._with(""):
            self.assertFalse(rl.is_exempt("203.0.113.7"))
            self.assertFalse(rl.is_exempt("unknown"))

    def test_an_address_entry_is_exact(self):
        with self._with("203.0.113.7, 2001:db8::1"):
            self.assertTrue(rl.is_exempt("203.0.113.7"))
            self.assertFalse(rl.is_exempt("203.0.113.70"))
            self.assertTrue(rl.is_exempt("2001:db8::1"))
            # Not its neighbours in the /64: an address entry is one address.
            self.assertFalse(rl.is_exempt("2001:db8::2"))

    def test_an_address_entry_matches_any_spelling(self):
        with self._with("2001:DB8:0:0::1, 203.0.113.7"):
            self.assertTrue(rl.is_exempt("2001:db8::1"))
            self.assertTrue(rl.is_exempt("::ffff:203.0.113.7"))

    def test_a_v6_prefix_entry_covers_its_network(self):
        with self._with("2001:db8:1:2::/64"):
            self.assertTrue(rl.is_exempt("2001:db8:1:2::7"))
            self.assertTrue(rl.is_exempt("2001:db8:1:2:ffff:ffff:ffff:ffff"))
            self.assertFalse(rl.is_exempt("2001:db8:1:3::7"))
            self.assertFalse(rl.is_exempt("203.0.113.7"))

    def test_a_v4_prefix_entry_covers_its_network(self):
        with self._with("198.51.100.0/24"):
            self.assertTrue(rl.is_exempt("198.51.100.200"))
            self.assertTrue(rl.is_exempt("::ffff:198.51.100.200"))
            self.assertFalse(rl.is_exempt("198.51.101.1"))

    def test_a_typo_never_widens_an_exemption(self):
        # Host bits set, or a prefix wider than /16 (IPv4) or /32 (IPv6), is
        # taken for a typo: ignored, and logged once.
        rl._exempt_rules.cache_clear()
        value = (
            "203.0.113.7/0, 2001:db8:1:2::5/6, 10.0.0.0/8, 2000::/16, "
            "198.51.100.0/24, 2001:db8::/32"
        )
        with self._with(value):
            with self.assertLogs("txwtf.core.ratelimit", "WARNING") as logs:
                self.assertFalse(rl.is_exempt("203.0.113.7"))
            self.assertEqual(len(logs.records), 4, logs.output)
            for address in ("8.8.8.8", "10.1.2.3", "2001:4860::1", "2000::1"):
                self.assertFalse(rl.is_exempt(address), address)
            self.assertTrue(rl.is_exempt("198.51.100.200"))
            self.assertTrue(rl.is_exempt("2001:db8:ffff::1"))
            with self.assertNoLogs("txwtf.core.ratelimit", "WARNING"):
                rl.is_exempt("203.0.113.7")  # parsed once per value

    def test_junk_entries_exempt_nobody_else(self):
        with self._with("not-an-ip, 2001:db8::/zz, 203.0.113.7"):
            self.assertTrue(rl.is_exempt("203.0.113.7"))
            self.assertFalse(rl.is_exempt("2001:db8::1"))
            self.assertFalse(rl.is_exempt("198.51.100.1"))
            self.assertFalse(rl.is_exempt("unknown"))


class TestExemptionIsConsultedByTheMiddleware(unittest.IsolatedAsyncioTestCase):
    """The bypass has to happen before any budget is consulted or charged."""

    async def test_exempt_client_skips_the_limiter_entirely(self):
        from txwtf.api.ratelimit import RateLimitMiddleware

        called = {"app": 0, "check": 0}

        async def _app(scope, receive, send):
            called["app"] += 1

        async def _never(*a, **kw):
            called["check"] += 1
            raise AssertionError("the limiter was consulted for an exempt client")

        mw = RateLimitMiddleware(_app)
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/oauth/token",
            "headers": [],
            "client": ("203.0.113.7", 51234),
        }

        with mock.patch.dict(
            "os.environ",
            {
                "TXWTF_RATE_LIMIT_EXEMPT_IPS": "203.0.113.7",
                "TXWTF_RATE_LIMIT_ENABLED": "1",
            },
        ):
            with mock.patch.object(rl, "check_rate_limit", _never):
                await mw(scope, lambda: None, lambda m: None)

        self.assertEqual(called["app"], 1, "request should pass straight through")
        self.assertEqual(called["check"], 0)

    async def test_a_non_exempt_client_still_reaches_the_limiter(self):
        from txwtf.api.ratelimit import RateLimitMiddleware

        consulted = {"n": 0}

        async def _app(scope, receive, send):
            pass

        async def _check(key, policy):
            consulted["n"] += 1
            return rl.RateDecision(
                allowed=True,
                policy=policy.name,
                limit=policy.limit,
                remaining=policy.limit,
                retry_after=0,
            )

        mw = RateLimitMiddleware(_app)
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/oauth/token",
            "headers": [],
            "client": ("198.51.100.200", 51234),
        }

        with mock.patch.dict(
            "os.environ",
            {
                "TXWTF_RATE_LIMIT_EXEMPT_IPS": "203.0.113.7",
                "TXWTF_RATE_LIMIT_ENABLED": "1",
            },
        ):
            with mock.patch.object(rl, "check_rate_limit", _check):
                await mw(scope, lambda: None, lambda m: None)

        self.assertGreaterEqual(consulted["n"], 1)

    async def test_an_exempt_v6_prefix_skips_the_limiter(self):
        from txwtf.api.ratelimit import RateLimitMiddleware

        called = {"app": 0}

        async def _app(scope, receive, send):
            called["app"] += 1

        async def _never(*a, **kw):
            raise AssertionError("the limiter was consulted for an exempt client")

        mw = RateLimitMiddleware(_app)
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/oauth/token",
            "headers": [],
            "client": ("2001:db8:1:2:aaaa::9", 51234),
        }
        with mock.patch.dict(
            "os.environ",
            {
                "TXWTF_RATE_LIMIT_EXEMPT_IPS": "2001:db8:1:2::/64",
                "TXWTF_RATE_LIMIT_ENABLED": "1",
            },
        ):
            with mock.patch.object(rl, "check_rate_limit", _never):
                await mw(scope, lambda: None, lambda m: None)
        self.assertEqual(called["app"], 1)


if __name__ == "__main__":
    unittest.main()
