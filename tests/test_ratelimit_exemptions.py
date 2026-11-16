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


if __name__ == "__main__":
    unittest.main()
