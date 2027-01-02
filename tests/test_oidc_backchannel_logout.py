"""
Tests for OIDC Back-Channel Logout 1.0.

Logout used to be local to whichever relying party the user clicked in: the
tx.wtf session ended and that one client's tokens were revoked, but every
other application the user was signed into stayed signed in. This propagates
the logout.

Two properties carry the weight. The logout token must be distinguishable
from an ID token -- an RP that mistook one for the other would treat a logout
as a login -- and the set of notified clients must be exactly those the user
actually holds a live token with, since notifying every registered client
would tell applications the user never used that the account exists.
"""

import os
import unittest
from unittest import mock

import jwt as pyjwt

from tests.utils import ensure_users, reset_test_database
from txwtf.core import oidc_flow
from txwtf.core.db import get_engine, get_session

_BC = "https://rp.example/backchannel-logout"


def _fake_httpx(on_post, status=200):
    """Stand in for httpx.AsyncClient, matching the streaming call site.

    Delivery uses `async with client.stream("POST", ...)` and reads only the
    status: a buffering post() would pull the relying party's whole response
    into the worker.
    """

    class _Resp:
        def __init__(self, code):
            self.status_code = code

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def __init__(self, **kwargs):
            on_post({"init": kwargs})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, data=None, headers=None):
            code = on_post(
                {"method": method, "url": url, "data": data, "headers": headers}
            )
            return _Resp(code if isinstance(code, int) else status)

    return _Client


def _allow_all_destinations():
    """Bypass the SSRF guard for tests about delivery mechanics.

    The guard itself is covered by
    test_delivery_is_refused_for_a_non_routable_destination and by
    tests/test_oidc_dynamic_registration.py.
    """
    return mock.patch.object(
        oidc_flow, "validate_backchannel_logout_uri", lambda uri, **kw: None
    )


class TestBackchannelLogout(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        # Core-level tests: one engine on the same URL reset_test_database
        # used, so the schema it just created is the one being written to.
        self._engine = get_engine(
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://",
            use_null_pool=True,
        )
        self.addAsyncCleanup(self._engine.dispose)
        # The users the tests issue tokens for (oidc_token.user_id is a
        # foreign key that PostgreSQL and MySQL enforce).
        await ensure_users(self._engine, 99, 1234)

    async def _client(self, name="rp", backchannel=_BC):
        async with get_session(self._engine) as session:
            client_id, _ = await oidc_flow.register_oidc_client(
                session,
                name,
                ["https://rp.example/cb"],
                backchannel_logout_uri=backchannel,
            )
        return client_id

    async def _token_for(self, client_id, user_id):
        async with get_session(self._engine) as session:
            return await oidc_flow.issue_access_token(
                session, client_id, user_id, "openid"
            )

    # -- the logout token -------------------------------------------------

    async def test_logout_token_shape(self):
        client_id = await self._client()
        async with get_session(self._engine) as session:
            token = await oidc_flow.create_logout_token(session, client_id, 42)

        claims = pyjwt.decode(token, options={"verify_signature": False})
        self.assertEqual(claims["aud"], client_id)
        self.assertEqual(claims["sub"], "42")
        self.assertIn(oidc_flow.BACKCHANNEL_LOGOUT_EVENT, claims["events"])
        self.assertTrue(claims["jti"])
        self.assertLessEqual(claims["exp"] - claims["iat"], 300)

    async def test_logout_token_carries_no_nonce(self):
        """A nonce is what would let an RP mistake this for an ID token.

        The spec forbids it precisely so a logout cannot be replayed as a
        login.
        """
        client_id = await self._client()
        async with get_session(self._engine) as session:
            token = await oidc_flow.create_logout_token(session, client_id, 42)
        claims = pyjwt.decode(token, options={"verify_signature": False})
        self.assertNotIn("nonce", claims)

    async def test_logout_token_verifies_against_the_published_keys(self):
        # An RP validates it exactly as it validates an ID token.
        client_id = await self._client()
        async with get_session(self._engine) as session:
            token = await oidc_flow.create_logout_token(session, client_id, 7)
            claims = await oidc_flow.verify_id_token(session, token)
        self.assertEqual(claims["sub"], "7")

    # -- who gets notified ------------------------------------------------

    async def test_only_clients_with_a_live_token_are_notified(self):
        """Notifying every registered client would leak the account's
        existence to applications the user never signed into."""
        used = await self._client("used")
        unused = await self._client("unused")
        await self._token_for(used, user_id=99)

        async with get_session(self._engine) as session:
            targets = await oidc_flow.clients_to_notify_on_logout(session, 99)

        ids = {c.client_id for c in targets}
        self.assertIn(used, ids)
        self.assertNotIn(unused, ids)

    async def test_clients_without_a_backchannel_uri_are_skipped(self):
        # An RP that has not published an endpoint must not be sent one.
        silent = await self._client("silent", backchannel=None)
        await self._token_for(silent, user_id=99)

        async with get_session(self._engine) as session:
            targets = await oidc_flow.clients_to_notify_on_logout(session, 99)
        self.assertEqual(targets, [])

    async def test_the_originating_client_is_excluded(self):
        # It already revoked its own tokens through the logout request; telling
        # it again is noise.
        a = await self._client("a")
        b = await self._client("b")
        await self._token_for(a, user_id=99)
        await self._token_for(b, user_id=99)

        async with get_session(self._engine) as session:
            targets = await oidc_flow.clients_to_notify_on_logout(
                session, 99, exclude_client_id=a
            )
        self.assertEqual([c.client_id for c in targets], [b])

    async def test_a_revoked_token_does_not_count_as_a_live_grant(self):
        client_id = await self._client("gone")
        await self._token_for(client_id, user_id=99)
        async with get_session(self._engine) as session:
            await oidc_flow.revoke_all_for_user_client(session, 99, client_id)

        async with get_session(self._engine) as session:
            targets = await oidc_flow.clients_to_notify_on_logout(session, 99)
        self.assertEqual(targets, [])

    async def test_another_users_grant_is_not_notified(self):
        client_id = await self._client("theirs")
        await self._token_for(client_id, user_id=1234)

        async with get_session(self._engine) as session:
            targets = await oidc_flow.clients_to_notify_on_logout(session, 99)
        self.assertEqual(targets, [])

    # -- delivery ---------------------------------------------------------

    async def test_delivery_streams_and_does_not_follow_redirects(self):
        client_id = await self._client("rp")
        await self._token_for(client_id, user_id=99)

        calls = []
        fake = _fake_httpx(lambda c: calls.append(c))

        with _allow_all_destinations(), mock.patch("httpx.AsyncClient", fake):
            delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 99)

        self.assertEqual(delivered, 1)
        init = calls[0]["init"]
        # A redirect would re-POST the token somewhere the client never
        # registered.
        self.assertFalse(init["follow_redirects"])
        self.assertEqual(calls[1]["method"], "POST")
        self.assertEqual(calls[1]["url"], _BC)
        self.assertIn("logout_token", calls[1]["data"])
        self.assertEqual(
            calls[1]["headers"]["Content-Type"], "application/x-www-form-urlencoded"
        )

    async def test_delivery_never_reads_the_response_body(self):
        """Only the status matters.

        A buffering post() would pull whatever the relying party chose to send
        into the worker's memory, unbounded, for a value that is discarded.
        """
        client_id = await self._client("rp")
        await self._token_for(client_id, user_id=99)

        read_attempts = []

        class _Resp:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            @property
            def content(self):
                read_attempts.append("content")
                raise AssertionError("delivery read the response body")

            async def aread(self):
                read_attempts.append("aread")
                raise AssertionError("delivery read the response body")

        class _Client:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, *a, **kw):
                return _Resp()

        with _allow_all_destinations(), mock.patch("httpx.AsyncClient", _Client):
            delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 99)

        self.assertEqual(delivered, 1)
        self.assertEqual(read_attempts, [])

    async def test_delivery_is_refused_for_a_non_routable_destination(self):
        """SSRF regression.

        The URI is fetched by the server, so the destination is re-checked at
        delivery -- a name that was safe at registration can be repointed at
        the internal network afterwards.
        """
        # Registration refuses a literal private address outright, so to get
        # such a row at all it has to arrive the way it would in reality: a
        # client registered with a public name whose DNS is later repointed,
        # or a row predating the validation. Rewrite it after the fact.
        client_id = await self._client("evil", backchannel="https://rp.example/bc")
        await self._token_for(client_id, user_id=99)
        async with get_session(self._engine) as session:
            client = await oidc_flow.get_oidc_client(session, client_id)
            client.backchannel_logout_uri = "https://10.0.0.5/bc"
            session.add(client)
            await session.commit()

        attempted = []

        class _Client:
            def __init__(self, **kw):
                attempted.append("constructed")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, *a, **kw):
                attempted.append("streamed")
                raise AssertionError("a request was made to a blocked address")

        with mock.patch("httpx.AsyncClient", _Client):
            delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 99)

        self.assertEqual(delivered, 0)
        self.assertEqual(attempted, [], "no connection should have been opened")

    async def test_a_failing_relying_party_does_not_break_logout(self):
        """Back-channel delivery is best-effort.

        The user's session has already ended; an RP that is down must not turn
        that into an error, and must not stop the other RPs being told.
        """
        good = await self._client("good")
        bad = await self._client("bad", backchannel="https://bad.example/bc")
        await self._token_for(good, user_id=99)
        await self._token_for(bad, user_id=99)

        def _on(call):
            if "bad.example" in str(call.get("url", "")):
                raise RuntimeError("connection refused")
            return 200

        with (
            _allow_all_destinations(),
            mock.patch("httpx.AsyncClient", _fake_httpx(_on)),
        ):
            delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 99)

        self.assertEqual(delivered, 1, "the healthy RP should still be notified")

    async def test_a_non_2xx_response_counts_as_undelivered(self):
        client_id = await self._client("grumpy")
        await self._token_for(client_id, user_id=99)

        with (
            _allow_all_destinations(),
            mock.patch("httpx.AsyncClient", _fake_httpx(lambda c: 400, status=400)),
        ):
            delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 99)
        self.assertEqual(delivered, 0)

    async def test_nothing_to_do_is_cheap_and_silent(self):
        delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 12345)
        self.assertEqual(delivered, 0)

    async def test_each_client_gets_a_token_addressed_to_itself(self):
        """A token audienced at another client would be rejected by the RP,
        and forwarding it would be a confused-deputy hazard."""
        a = await self._client("a")
        b = await self._client("b", backchannel="https://b.example/bc")
        await self._token_for(a, user_id=99)
        await self._token_for(b, user_id=99)

        seen = {}

        def _on(call):
            if "url" in call:
                claims = pyjwt.decode(
                    call["data"]["logout_token"], options={"verify_signature": False}
                )
                seen[call["url"]] = claims["aud"]
            return 200

        with (
            _allow_all_destinations(),
            mock.patch("httpx.AsyncClient", _fake_httpx(_on)),
        ):
            await oidc_flow.propagate_backchannel_logout(self._engine, 99)

        self.assertEqual(seen[_BC], a)
        self.assertEqual(seen["https://b.example/bc"], b)

    async def test_fan_out_is_bounded(self):
        """One logout must not open a socket per notified client at once."""
        self.assertLessEqual(oidc_flow.BACKCHANNEL_MAX_CONCURRENCY, 16)
        self.assertGreaterEqual(oidc_flow.BACKCHANNEL_MAX_CONCURRENCY, 1)

        for i in range(8):
            cid = await self._client(f"rp{i}", backchannel=f"https://rp{i}.example/bc")
            await self._token_for(cid, user_id=99)

        import anyio

        live = {"now": 0, "peak": 0}

        class _Resp:
            status_code = 200

            async def __aenter__(self):
                live["now"] += 1
                live["peak"] = max(live["peak"], live["now"])
                await anyio.sleep(0.02)
                return self

            async def __aexit__(self, *a):
                live["now"] -= 1
                return False

        class _Client:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, *a, **kw):
                return _Resp()

        with _allow_all_destinations(), mock.patch("httpx.AsyncClient", _Client):
            delivered = await oidc_flow.propagate_backchannel_logout(self._engine, 99)

        self.assertEqual(delivered, 8)
        self.assertLessEqual(
            live["peak"],
            oidc_flow.BACKCHANNEL_MAX_CONCURRENCY,
            "fan-out exceeded the concurrency limit",
        )


if __name__ == "__main__":
    unittest.main()
