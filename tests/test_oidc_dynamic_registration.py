"""
Tests for dynamic client registration (RFC 7591).

Registration looks like a self-service act but is a privileged one: a
registered client can put this provider's name on a consent screen and ask
users to approve it. The properties worth pinning are therefore mostly about
refusal -- that the endpoint is inert unless deliberately enabled, that it
demands the initial access token, and that it will not accept a redirect URI
which cannot be matched exactly or which would leak an authorization code.
"""

import unittest
from unittest import mock

import httpx
from asgi_lifespan import LifespanManager

from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import oidc_flow

_REGISTER = "/oauth/register"
_TOKEN = "an-initial-access-token"

_MINIMAL = {
    "client_name": "conformance suite",
    "redirect_uris": ["https://rp.example/callback"],
}


class TestRedirectURIValidation(unittest.TestCase):
    """Pure validation, no HTTP -- the rules are the security boundary."""

    def test_accepts_https_and_loopback_and_private_schemes(self):
        for uri in [
            "https://rp.example/callback",
            "https://rp.example:8443/cb?x=1",
            "http://localhost:8080/cb",
            "http://127.0.0.1:1234/cb",
            "app.txwtf:/callback",
            "com.example.app:/oauth2redirect",
        ]:
            with self.subTest(uri=uri):
                self.assertIsNone(oidc_flow.validate_redirect_uri(uri))

    def test_rejects_plaintext_http_to_a_real_host(self):
        # http on the wire exposes the authorization code on the one hop that
        # actually carries it.
        problem = oidc_flow.validate_redirect_uri("http://rp.example/cb")
        self.assertIsNotNone(problem)
        self.assertIn("loopback", problem)

    def test_rejects_a_fragment(self):
        # OIDC Core 3.1.2.1 forbids it, and the fragment is where an implicit
        # response would land.
        problem = oidc_flow.validate_redirect_uri("https://rp.example/cb#frag")
        self.assertIsNotNone(problem)
        self.assertIn("fragment", problem)

    def test_rejects_wildcards(self):
        # Matching is exact, so a wildcard is never expanded -- it would be a
        # URI no browser ever sends.
        problem = oidc_flow.validate_redirect_uri("https://*.example/cb")
        self.assertIsNotNone(problem)
        self.assertIn("wildcard", problem)

    def test_rejects_relative_and_empty(self):
        self.assertIsNotNone(oidc_flow.validate_redirect_uri("/callback"))
        self.assertIsNotNone(oidc_flow.validate_redirect_uri(""))
        self.assertIsNotNone(oidc_flow.validate_redirect_uri("   "))

    def test_rejects_untrimmed(self):
        # Stored as newline-joined text and matched exactly, so stray
        # whitespace produces a client that can never complete a flow.
        self.assertIsNotNone(oidc_flow.validate_redirect_uri(" https://rp.example/cb"))

    def test_the_list_form_reports_the_first_problem(self):
        self.assertIsNone(oidc_flow.validate_redirect_uris(["https://a.example/cb"]))
        self.assertIsNotNone(oidc_flow.validate_redirect_uris([]))
        problem = oidc_flow.validate_redirect_uris(
            ["https://a.example/cb", "http://b.example/cb"]
        )
        self.assertIsNotNone(problem)
        self.assertIn("b.example", problem)


class _RegistrationCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    def _client(self, app, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers,
        )


class TestRegistrationDisabled(_RegistrationCase):
    """With no initial access token configured the endpoint is inert."""

    async def test_registration_is_refused(self):
        with mock.patch.dict("os.environ", {"TXWTF_OIDC_REGISTRATION_TOKEN": ""}):
            async with LifespanManager(self._app, startup_timeout=30) as m:
                async with self._client(m.app) as ac:
                    resp = await ac.post(_REGISTER, json=_MINIMAL)
                    self.assertEqual(resp.status_code, 403, resp.text)
                    self.assertEqual(resp.json()["error"], "access_denied")

    async def test_discovery_does_not_advertise_the_endpoint(self):
        # A registration_endpoint that always 403s is worse than none: relying
        # parties discover it and try it.
        with mock.patch.dict("os.environ", {"TXWTF_OIDC_REGISTRATION_TOKEN": ""}):
            async with LifespanManager(self._app, startup_timeout=30) as m:
                async with self._client(m.app) as ac:
                    doc = (await ac.get("/.well-known/openid-configuration")).json()
                    self.assertNotIn("registration_endpoint", doc)


class TestRegistrationEnabled(_RegistrationCase):
    def setUp(self):
        self._env = mock.patch.dict(
            "os.environ", {"TXWTF_OIDC_REGISTRATION_TOKEN": _TOKEN}
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    async def test_discovery_advertises_the_endpoint(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app) as ac:
                doc = (await ac.get("/.well-known/openid-configuration")).json()
                self.assertTrue(
                    doc["registration_endpoint"].endswith("/oauth/register")
                )

    async def test_a_missing_token_is_refused(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app) as ac:
                resp = await ac.post(_REGISTER, json=_MINIMAL)
                self.assertEqual(resp.status_code, 401, resp.text)
                self.assertEqual(resp.json()["error"], "invalid_token")

    async def test_a_wrong_token_is_refused(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token="not-the-token") as ac:
                resp = await ac.post(_REGISTER, json=_MINIMAL)
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_registers_a_confidential_client(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(_REGISTER, json=_MINIMAL)

            self.assertEqual(resp.status_code, 201, resp.text)
            body = resp.json()
            self.assertTrue(body["client_id"])
            self.assertTrue(body["client_secret"])
            # RFC 7591 §3.2.1: 0 means the secret does not expire.
            self.assertEqual(body["client_secret_expires_at"], 0)
            self.assertIsInstance(body["client_id_issued_at"], int)
            self.assertEqual(body["redirect_uris"], _MINIMAL["redirect_uris"])
            self.assertEqual(body["response_types"], ["code"])
            self.assertEqual(resp.headers.get("cache-control"), "no-store")

    async def test_the_registered_client_actually_exists(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                body = (await ac.post(_REGISTER, json=_MINIMAL)).json()

            from txwtf.core.db import get_session

            async with get_session(self._app._engine) as session:
                client = await oidc_flow.get_oidc_client(session, body["client_id"])
                self.assertIsNotNone(client)
                self.assertEqual(client.client_name, "conformance suite")
                self.assertEqual(
                    oidc_flow.client_redirect_uris(client),
                    _MINIMAL["redirect_uris"],
                )

    async def test_auth_method_none_yields_a_public_client(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    json={**_MINIMAL, "token_endpoint_auth_method": "none"},
                )

            self.assertEqual(resp.status_code, 201, resp.text)
            body = resp.json()
            # A public client has no secret by construction; returning an
            # empty one would imply it could authenticate with it.
            self.assertNotIn("client_secret", body)
            self.assertEqual(body["token_endpoint_auth_method"], "none")

    async def test_rejects_a_plaintext_redirect_uri(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    json={
                        "client_name": "sloppy",
                        "redirect_uris": ["http://evil.example/cb"],
                    },
                )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "invalid_redirect_uri")

    async def test_rejects_missing_redirect_uris(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(_REGISTER, json={"client_name": "nowhere"})
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "invalid_redirect_uri")

    async def test_rejects_an_unnamed_client(self):
        # The name is what the user sees on the consent screen.
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER, json={"redirect_uris": ["https://rp.example/cb"]}
                )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "invalid_client_metadata")

    async def test_rejects_an_unsupported_grant_type(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    json={**_MINIMAL, "grant_types": ["implicit"]},
                )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "invalid_client_metadata")

    async def test_rejects_an_unsupported_response_type(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    json={**_MINIMAL, "response_types": ["token"]},
                )
            self.assertEqual(resp.status_code, 400, resp.text)

    async def test_rejects_an_unsupported_auth_method(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    json={
                        **_MINIMAL,
                        "token_endpoint_auth_method": "private_key_jwt",
                    },
                )
            self.assertEqual(resp.status_code, 400, resp.text)

    async def test_unknown_metadata_members_are_ignored(self):
        # RFC 7591 §2: a server ignores metadata it does not understand.
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    json={**_MINIMAL, "logo_uri": "https://rp.example/logo.png"},
                )
            self.assertEqual(resp.status_code, 201, resp.text)

    async def test_a_non_json_body_is_a_metadata_error(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app, token=_TOKEN) as ac:
                resp = await ac.post(
                    _REGISTER,
                    content=b"not json",
                    headers={"Content-Type": "application/json"},
                )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "invalid_client_metadata")


if __name__ == "__main__":
    unittest.main()


class TestRedirectURIHardening(unittest.TestCase):
    """Regressions from the pre-merge adversarial review.

    Each of these passed validation at one point and should not have.
    """

    def test_executable_schemes_are_refused(self):
        # The redirect URI is rendered into the authorize response, including
        # the form action of a form_post response, so one of these is stored
        # XSS wearing a redirect's clothing.
        for uri in [
            "javascript:alert(1)",
            "JavaScript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "file:///etc/passwd",
            "blob:https://x.example/uuid",
            "about:blank",
        ]:
            with self.subTest(uri=uri):
                self.assertIsNotNone(
                    oidc_flow.validate_redirect_uri(uri),
                    f"{uri!r} must not be registrable",
                )

    def test_private_use_schemes_must_be_reverse_dns(self):
        # Requiring the dot is what stops the private-use branch being a
        # catch-all that readmits every scheme just rejected above.
        self.assertIsNone(oidc_flow.validate_redirect_uri("com.example.app:/cb"))
        self.assertIsNone(oidc_flow.validate_redirect_uri("app.txwtf:/callback"))
        self.assertIsNotNone(oidc_flow.validate_redirect_uri("myapp:/callback"))
        self.assertIsNotNone(oidc_flow.validate_redirect_uri("whatever:/cb"))

    def test_embedded_line_breaks_are_refused(self):
        """Entries are stored newline-joined and read back with splitlines().

        An embedded break therefore registers a SECOND redirect URI that
        validation never saw, straight into an allow-list that is otherwise
        matched exactly. splitlines() breaks on far more than \n.
        """
        for sep in ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]:
            uri = f"https://good.example/cb{sep}https://evil.example/cb"
            with self.subTest(sep=repr(sep)):
                self.assertIsNotNone(
                    oidc_flow.validate_redirect_uri(uri),
                    f"separator {sep!r} smuggled a second URI",
                )

    def test_the_smuggling_round_trip_is_actually_closed(self):
        """The property that matters, stated end to end.

        Whatever survives validation must split back into exactly the entries
        that were validated -- no more.
        """
        candidates = [
            "https://a.example/cb\nhttps://evil.example/cb",
            "https://a.example/cb https://evil.example/cb",
            "https://a.example/cb\rhttps://evil.example/cb",
        ]
        for uri in candidates:
            with self.subTest(uri=uri):
                if oidc_flow.validate_redirect_uris([uri]) is None:
                    stored = "\n".join([uri])
                    self.assertEqual(
                        len(stored.splitlines()),
                        1,
                        "validation accepted a value that stores as >1 URI",
                    )

    def test_control_characters_and_backslashes_are_refused(self):
        self.assertIsNotNone(
            oidc_flow.validate_redirect_uri("https://x.example/\x00cb")
        )
        # urlsplit and a WHATWG browser disagree about where the authority
        # ends when a backslash is present, so the validated host is not
        # necessarily the host contacted.
        self.assertIsNotNone(
            oidc_flow.validate_redirect_uri("http://127.0.0.1\@evil.example/cb")
        )

    def test_ordinary_uris_still_pass(self):
        for uri in [
            "https://rp.example/callback",
            "https://rp.example:8443/cb?x=1",
            "http://localhost:8080/cb",
            "http://127.0.0.1:1234/cb",
            "com.example.app:/oauth2redirect",
        ]:
            with self.subTest(uri=uri):
                self.assertIsNone(oidc_flow.validate_redirect_uri(uri))


class TestBackchannelURIValidation(unittest.TestCase):
    """The back-channel URI is fetched by the SERVER, so it is an SSRF sink.

    The repo already has txwtf.core.net_guard for every other outbound fetch;
    this path has to go through the same door.
    """

    def test_literal_private_addresses_are_refused_without_dns(self):
        """An IP literal needs no resolver, so registration rejects it up front."""
        for uri in [
            "https://127.0.0.1/bc",
            "https://10.0.0.5/bc",
            "https://169.254.169.254/latest/meta-data/",
            "https://192.168.1.1/bc",
            "https://[::1]/bc",
            "https://0.0.0.0/bc",
        ]:
            with self.subTest(uri=uri):
                self.assertIsNotNone(
                    oidc_flow.validate_backchannel_logout_uri(uri),
                    f"{uri!r} must not be registrable",
                )

    def test_names_are_resolved_only_at_delivery(self):
        """Registration validates shape; DNS is checked when the request leaves.

        A resolver blip must not stop an administrator registering a valid
        relying party, and a name that resolves safely at registration can be
        repointed afterwards -- so the registration-time answer would be worth
        little either way.
        """
        # Shape-only: passes even though the name does not resolve here.
        self.assertIsNone(
            oidc_flow.validate_backchannel_logout_uri("https://rp.example/bc")
        )
        # With resolve=True the same value is rejected, because "localhost"
        # resolves to loopback.
        self.assertIsNotNone(
            oidc_flow.validate_backchannel_logout_uri(
                "https://localhost/bc", resolve=True
            )
        )

    def test_plaintext_and_non_http_schemes_are_refused(self):
        # A logout token is a signed assertion naming a user; http hands it to
        # anyone on the path.
        self.assertIsNotNone(
            oidc_flow.validate_backchannel_logout_uri("http://rp.example/bc")
        )
        for uri in ["file:///etc/passwd", "gopher://x/1", "data:text/plain,x"]:
            with self.subTest(uri=uri):
                self.assertIsNotNone(oidc_flow.validate_backchannel_logout_uri(uri))

    def test_empty_and_malformed_are_refused(self):
        self.assertIsNotNone(oidc_flow.validate_backchannel_logout_uri(""))
        self.assertIsNotNone(oidc_flow.validate_backchannel_logout_uri("   "))
        self.assertIsNotNone(oidc_flow.validate_backchannel_logout_uri("https://"))
        self.assertIsNotNone(
            oidc_flow.validate_backchannel_logout_uri("https://x.example/\x00")
        )

    def test_a_public_https_endpoint_is_accepted(self):
        self.assertIsNone(
            oidc_flow.validate_backchannel_logout_uri(
                "https://cvcpkg.org/oidc/backchannel-logout"
            )
        )
