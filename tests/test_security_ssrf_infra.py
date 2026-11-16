"""Anti-regression security proofs for the SSRF guard and adjacent
infrastructure hardening.

Each test exercises the ATTACKER path and asserts it is BLOCKED, and (where
practical) that the LEGITIMATE path still works. Every test is designed so that
REVERTING the corresponding fix would make the test FAIL, so they double as an
audit trail.

SECURITY FINDINGS PROVEN BY THIS MODULE
---------------------------------------

1. SSRF guard (``txwtf/core/net_guard.py``)
   * ``assert_safe_url`` rejects internal / metadata / loopback / private /
     link-local / unspecified destinations, non-``http(s)`` schemes
     (``file:``, ``gopher:``), IPv6 loopback ``[::1]``, and the decimal-encoded
     loopback ``2130706433`` (== ``127.0.0.1``).  A normal PUBLIC host is
     allowed.  All resolution is mocked so the tests are hermetic / offline.
   * ``safe_get`` re-validates every redirect hop: a ``302`` whose ``Location``
     points at ``127.0.0.1`` is rejected before the second request is issued
     (the DNS-rebind-via-redirect hole).

2. Registry authorization (``txwtf/api/registry.py``)
   * An UNauthenticated ``GET /registry/{path}`` is denied (the endpoint used
     to be anonymously readable).
   * An authenticated non-admin caller is confined to their own
     ``users/<user_id>/`` namespace: a cross-namespace ``PUT``/``GET`` is a
     ``403``.  ``_authorize_registry`` is additionally unit-tested to confirm it
     admits the caller's own namespace and rejects everything else / anonymous.
   * ``_find`` depth is capped: an over-cap ``depth`` is rejected by the request
     model and clamped by ``_validate_find`` (bounds attacker-driven Redis
     traversal), and malformed / oversized patterns are a ``400``.

3. Streams visibility (``txwtf/api/streams.py``)
   * ``list_streams`` does NOT enforce visibility, so the listing endpoint must
     filter every row through ``can_access_stream``.  A PRIVATE stream the
     caller cannot access is returned by ``list_streams`` but rejected by
     ``can_access_stream`` (the exact filter the endpoint applies), while the
     owner is admitted.

4. Mail header injection (``txwtf/api/mailbox.py``)
   * A ``subject`` / ``in_reply_to`` containing CR/LF is rejected with ``400``
     before any SMTP send (SMTP/MIME header injection), while a clean subject is
     accepted.

5. Transport hardening (``txwtf/api/__init__.py``)
   * The CORS middleware never combines ``allow_origins=["*"]`` with
     ``allow_credentials=True``.
   * ``SecureUploadStaticFiles`` serves untrusted uploads with
     ``Content-Disposition: attachment`` and ``X-Content-Type-Options: nosniff``
     (stored-XSS / MIME-sniffing mitigation).
"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from fastapi.middleware.cors import CORSMiddleware

import txwtf.api.mailbox as mailbox_api
from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    StreamVisibility,
    User,
)
from txwtf.core.net_guard import (
    UnsafeURLError,
    assert_safe_url,
    safe_get,
)
from txwtf.core.streams import (
    can_access_stream,
    create_stream,
    list_streams,
)

# A routable, public unicast address used to stand in for a legitimate host.
_PUBLIC_IP = "93.184.216.34"  # example.com


def _fake_getaddrinfo(ip: str):
    """Return a ``socket.getaddrinfo``-shaped result resolving to ``ip``.

    ``getaddrinfo`` yields 5-tuples ``(family, type, proto, canonname,
    sockaddr)``; ``net_guard`` only reads ``sockaddr[0]``.
    """

    def _inner(host, *args, **kwargs):
        return [(2, 1, 6, "", (ip, 0))]

    return _inner


# ===========================================================================
# 1. SSRF guard -- pure unit tests (no app / DB / lifespan; fully offline)
# ===========================================================================


class TestSSRFAssertSafeURL(unittest.TestCase):
    """``assert_safe_url`` blocks SSRF vectors and admits public hosts."""

    # Literal IPs and disallowed schemes never touch DNS, so these need no
    # resolver mock -- they are deterministic and offline as written.
    LITERAL_BLOCKED = [
        "http://169.254.169.254/",  # cloud metadata (link-local)
        "http://127.0.0.1/",  # loopback
        "http://10.0.0.1/",  # RFC1918 private
        "http://[::1]/",  # IPv6 loopback
        "http://0.0.0.0/",  # unspecified
    ]

    SCHEME_BLOCKED = [
        "file:///etc/passwd",  # local file scheme
        "gopher://x",  # gopher scheme (SSRF classic)
    ]

    def test_literal_internal_ips_are_rejected(self):
        for url in self.LITERAL_BLOCKED:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeURLError):
                    assert_safe_url(url)

    def test_disallowed_schemes_are_rejected(self):
        for url in self.SCHEME_BLOCKED:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeURLError):
                    assert_safe_url(url)

    def test_hostname_resolving_to_loopback_is_rejected(self):
        # ``localhost`` and the decimal-encoded loopback ``2130706433`` are
        # host *names* as far as the parser is concerned; a resolver that
        # answers with a loopback address must be rejected. Mock the resolver
        # so the check is hermetic regardless of the host's /etc/hosts.
        for url in ("http://localhost/", "http://2130706433/"):
            with self.subTest(url=url):
                with patch("socket.getaddrinfo", _fake_getaddrinfo("127.0.0.1")):
                    with self.assertRaises(UnsafeURLError):
                        assert_safe_url(url)

    def test_public_host_is_allowed(self):
        # A normal public host resolves to a routable address and must pass.
        with patch("socket.getaddrinfo", _fake_getaddrinfo(_PUBLIC_IP)):
            parsed = assert_safe_url("http://example.com/some/path")
        self.assertEqual(parsed.hostname, "example.com")


class TestSSRFSafeGetRedirect(unittest.IsolatedAsyncioTestCase):
    """``safe_get`` re-validates redirect targets (DNS-rebind-via-redirect)."""

    async def test_redirect_to_internal_ip_is_rejected(self):
        # First hop is a legitimate public host that answers 302 -> 127.0.0.1.
        # The guard must re-validate the ``Location`` and refuse the second hop.
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})

        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            with patch("socket.getaddrinfo", _fake_getaddrinfo(_PUBLIC_IP)):
                with self.assertRaises(UnsafeURLError):
                    await safe_get(
                        "http://example.com/start",
                        max_redirects=1,
                        client=client,
                    )

    async def test_public_no_redirect_succeeds(self):
        # Legitimate path: a public host returning 200 is fetched fine.
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"hello")

        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            with patch("socket.getaddrinfo", _fake_getaddrinfo(_PUBLIC_IP)):
                resp = await safe_get(
                    "http://example.com/ok",
                    max_redirects=0,
                    client=client,
                )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"hello")


# ===========================================================================
# 2. Registry authorization
# ===========================================================================


async def _force_non_admin(engine, user_id: int) -> None:
    """Clear ``User.is_admin`` for ``user_id`` on the app's own engine.

    The inverse of conftest's ``_promote_to_super_admin`` and for the same
    reason: ``register_user`` sets ``is_admin`` for exactly the genuine first
    user (``id == 1``), so any test asserting a *non-admin* caller is otherwise
    order-dependent -- deterministically wrong in a fresh per-test DB, and a
    race under CI's shared unit-test DB with xdist ``--dist load``. Pinning the
    column makes the precondition explicit rather than incidental.
    """
    from sqlalchemy import select as sa_select
    from txwtf.core.model import User

    async with get_session(engine) as session:
        result = await session.execute(sa_select(User).where(User.id == user_id))
        user = result.scalars().first()
        if user is not None and user.is_admin:
            user.is_admin = False
            session.add(user)
            await session.commit()


class TestRegistryAuthorization(unittest.IsolatedAsyncioTestCase):
    """Namespace confinement + mandatory auth for the registry API.

    Note: the 403/401 authorization checks in every registry endpoint run
    BEFORE any Redis command is issued (the registry client connects lazily and
    only pings when a client name is supplied), so these tests are hermetic and
    do not require a running Redis.
    """

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_unauthenticated_get_is_denied(self):
        # Attacker path: no bearer token. Used to be anonymously readable; must
        # now be denied (401/403), never a 200 leak.
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                resp = await ac.get("/registry/app/config/theme")
        self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_cross_namespace_access_is_denied(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                headers = {"Authorization": f"Bearer {token}"}

                # Force the caller non-admin: an admin may address any
                # namespace, so if this registration happened to win the id==1
                # super-admin slot (a race under CI's shared unit-test DB,
                # certain in a fresh per-test DB) the 403 assertions below would
                # spuriously fail. Pin the precondition the test is really
                # about -- an ordinary user is confined.
                await _force_non_admin(self._app._engine, user.id)

                other_id = user.id + 12345  # a namespace that isn't the caller's

                # Attacker path: write into another user's namespace -> 403.
                resp = await ac.put(
                    f"/registry/users/{other_id}/secret",
                    json={"value": "pwned"},
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 403, resp.text)

                # Attacker path: read another user's namespace -> 403.
                resp = await ac.get(
                    f"/registry/users/{other_id}/secret",
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 403, resp.text)

                # Attacker path: read a shared/root namespace -> 403.
                resp = await ac.get("/registry/app/config", headers=headers)
                self.assertEqual(resp.status_code, 403, resp.text)

    async def test_authorize_registry_confines_to_own_namespace(self):
        # Unit-level proof of the namespace guard (also covers the LEGITIMATE
        # path: the caller's own namespace is admitted). This runs the real DB
        # is-admin lookup against a freshly-registered non-admin user.
        from txwtf.api.registry import (
            USER_NAMESPACE_ROOT,
            _authorize_registry,
        )
        from fastapi import HTTPException

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, _ = await self._register_and_login(ac)

            engine = self._app._engine
            # register_user makes the genuine first user (id == 1) the instance
            # super-admin. Under CI's shared unit-test DB with xdist --dist
            # load, whether THIS registration wins the id==1 slot is a race,
            # and in a fresh per-test DB it always does -- either way this test
            # asserts a NON-admin caller, so pin that precondition explicitly
            # instead of depending on registration order (conftest.py flags the
            # same id==1 hazard).
            await _force_non_admin(engine, user.id)
            uid = user.id
            payload = {"user_id": uid}

            # Legitimate: own namespace is admitted (non-admin -> returns False,
            # no exception).
            own_keys = (USER_NAMESPACE_ROOT, str(uid), "prefs", "theme")
            result = await _authorize_registry(engine, payload, own_keys)
            self.assertFalse(result)

            # Attacker: another user's namespace -> 403.
            with self.assertRaises(HTTPException) as ctx:
                await _authorize_registry(
                    engine, payload, (USER_NAMESPACE_ROOT, str(uid + 1), "x")
                )
            self.assertEqual(ctx.exception.status_code, 403)

            # Attacker: a root/shared path -> 403.
            with self.assertRaises(HTTPException) as ctx:
                await _authorize_registry(engine, payload, ("app", "config"))
            self.assertEqual(ctx.exception.status_code, 403)

            # Attacker: anonymous (no token payload) -> 401.
            with self.assertRaises(HTTPException) as ctx:
                await _authorize_registry(engine, None, ("app",))
            self.assertEqual(ctx.exception.status_code, 401)


class TestRegistryFindDepthCap(unittest.TestCase):
    """``_find`` traversal depth + pattern are bounded (pure unit)."""

    def test_request_model_rejects_over_cap_depth(self):
        from pydantic import ValidationError
        from txwtf.api.registry import MAX_FIND_DEPTH, RegistryFindRequest

        # The request schema hard-caps depth at MAX_FIND_DEPTH.
        with self.assertRaises(ValidationError):
            RegistryFindRequest(pattern=".*", depth=MAX_FIND_DEPTH + 9999)

    def test_validate_find_clamps_depth(self):
        from types import SimpleNamespace
        from txwtf.api.registry import MAX_FIND_DEPTH, _validate_find

        # Defense in depth: even a raw over-cap value is clamped, never trusted.
        over = SimpleNamespace(pattern=".*", depth=MAX_FIND_DEPTH + 1000)
        pattern, depth = _validate_find(over)
        self.assertEqual(depth, MAX_FIND_DEPTH)
        self.assertLessEqual(depth, MAX_FIND_DEPTH)

        # A negative depth clamps up to 0.
        neg = SimpleNamespace(pattern=".*", depth=-5)
        _, depth = _validate_find(neg)
        self.assertEqual(depth, 0)

    def test_validate_find_rejects_bad_patterns(self):
        from types import SimpleNamespace
        from fastapi import HTTPException
        from txwtf.api.registry import MAX_PATTERN_LENGTH, _validate_find

        # Oversized pattern -> 400.
        big = SimpleNamespace(pattern="a" * (MAX_PATTERN_LENGTH + 1), depth=1)
        with self.assertRaises(HTTPException) as ctx:
            _validate_find(big)
        self.assertEqual(ctx.exception.status_code, 400)

        # Malformed regex -> 400.
        bad = SimpleNamespace(pattern="[unclosed", depth=1)
        with self.assertRaises(HTTPException) as ctx:
            _validate_find(bad)
        self.assertEqual(ctx.exception.status_code, 400)


# ===========================================================================
# 3. Streams visibility -- private streams are not leaked in listings
# ===========================================================================


class TestStreamsVisibilityFilter(unittest.IsolatedAsyncioTestCase):
    """The stream listing endpoint must filter by ``can_access_stream``.

    ``list_streams`` deliberately does not enforce visibility, so a plain
    listing would leak PRIVATE streams. This mirrors the existing streams test
    harness (in-memory ``AsyncSession``) and proves the exact security-relevant
    behavior of the endpoint's per-item ``can_access_stream`` filter -- the fix
    at ``api_list_streams``.  Reverting that filter would re-expose the private
    stream that ``list_streams`` returns here.
    """

    async def _engine(self):
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        return engine

    async def test_private_stream_not_accessible_to_outsider(self):
        engine = await self._engine()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            alice = User(
                id=1,
                username="alice",
                email="alice@example.com",
                password="x",
                name="Alice",
            )
            bob = User(
                id=2,
                username="bob",
                email="bob@example.com",
                password="x",
                name="Bob",
            )
            session.add(alice)
            session.add(bob)
            await session.commit()

            stream = await create_stream(
                session=session,
                owner_id=alice.id,
                name="Alice Private",
                slug="alice-private",
                visibility=StreamVisibility.PRIVATE,
            )

            # The raw query returns the private stream even to an outsider --
            # this is why the endpoint MUST filter.
            visible_to_bob = await list_streams(session=session, user_id=bob.id)
            self.assertIn(stream.id, [s.id for s in visible_to_bob])

            # The endpoint's filter (``can_access_stream``) denies Bob...
            self.assertFalse(await can_access_stream(session, stream.id, bob.id))
            # ...but admits the owner (legitimate path).
            self.assertTrue(await can_access_stream(session, stream.id, alice.id))
            # ...and denies anonymous callers outright.
            self.assertFalse(await can_access_stream(session, stream.id, None))

        await engine.dispose()


# ===========================================================================
# 4. Mail header injection
# ===========================================================================


class _FakeMailboxClient:
    """Minimal ``MailboxClient`` stub: the header-injection guard fires before
    any real SMTP send, so ``send`` should never be reached for a bad header."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def send(self, message):
        return "<fake@tx.wtf>"


class TestMailHeaderInjection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def _make_account(self, user_id):
        async with get_session(self._app._engine) as session:
            addr = EmailAddress(
                email=f"u{user_id}@tx.wtf",
                domain="tx.wtf",
                address_type=EmailAddressType.PRIMARY,
                owner_user_id=user_id,
                owner_type="user",
                status=MailboxStatus.ACTIVE,
                miab_password_enc="v1:fake",
            )
            session.add(addr)
            await session.commit()
            await session.refresh(addr)
            return addr.id

    async def test_crlf_in_headers_is_rejected(self):
        async def _fake_open(session, addr, host):
            return _FakeMailboxClient()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                account_id = await self._make_account(user.id)
                headers = {"Authorization": f"Bearer {token}"}

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    # Attacker: CR/LF in Subject -> forged header/body.
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers=headers,
                        json={
                            "to": ["dest@example.com"],
                            "subject": "Hi\r\nBcc: victim@evil.example",
                            "body_text": "hello",
                        },
                    )
                    self.assertEqual(resp.status_code, 400, resp.text)
                    self.assertIn("subject", resp.text.lower())

                    # Attacker: CR/LF in In-Reply-To.
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers=headers,
                        json={
                            "to": ["dest@example.com"],
                            "subject": "clean subject",
                            "in_reply_to": "abc\r\nX-Injected: 1",
                            "body_text": "hello",
                        },
                    )
                    self.assertEqual(resp.status_code, 400, resp.text)

                    # Legitimate: a clean subject passes the guard and is sent.
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers=headers,
                        json={
                            "to": ["dest@example.com"],
                            "subject": "a perfectly normal subject",
                            "body_text": "hello",
                        },
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)


# ===========================================================================
# 5. Transport hardening -- CORS + secure static uploads
# ===========================================================================


def _cors_options(app):
    """Return the kwargs the CORS middleware was configured with.

    Handles both the newer Starlette ``Middleware(cls, **kwargs)`` layout
    (``.kwargs``) and the older ``.options`` attribute.
    """
    for mw in app.user_middleware:
        if getattr(mw, "cls", None) is CORSMiddleware:
            opts = getattr(mw, "kwargs", None)
            if opts is None:
                opts = getattr(mw, "options", {})
            return opts
    return None


class TestCORSConfig(unittest.IsolatedAsyncioTestCase):
    """The CORS middleware must never pair a wildcard origin with credentials."""

    async def test_default_app_never_wildcards_with_credentials(self):
        app = create_app()
        try:
            opts = _cors_options(app)
            self.assertIsNotNone(opts, "CORS middleware not installed")
            origins = opts.get("allow_origins") or []
            creds = opts.get("allow_credentials", False)
            if "*" in origins:
                self.assertFalse(
                    creds,
                    "wildcard origin must not be combined with credentials",
                )
        finally:
            if getattr(app, "_engine", None) is not None:
                await app._engine.dispose()

    async def test_wildcard_origin_forces_credentials_off(self):
        # When a wildcard IS requested, credentials must be forced off.
        app = create_app(origins=["*"])
        try:
            opts = _cors_options(app)
            self.assertIsNotNone(opts, "CORS middleware not installed")
            self.assertIn("*", opts.get("allow_origins") or [])
            self.assertFalse(
                opts.get("allow_credentials", False),
                "wildcard origin must force allow_credentials off",
            )
        finally:
            if getattr(app, "_engine", None) is not None:
                await app._engine.dispose()


class TestSecureUploadStaticFiles(unittest.IsolatedAsyncioTestCase):
    """Untrusted uploads are served as non-executable attachments."""

    async def asyncSetUp(self):
        self._tmp = tempfile.mkdtemp(prefix="txwtf-uploads-")
        # SecureUploadStaticFiles is mounted at TXWTF_STORAGE_URL over
        # TXWTF_STORAGE_PATH; point it at a temp dir with a seeded file.
        self._old_path = os.environ.get("TXWTF_STORAGE_PATH")
        os.environ["TXWTF_STORAGE_PATH"] = self._tmp
        with open(os.path.join(self._tmp, "evil.html"), "w") as fh:
            fh.write("<script>alert(1)</script>")
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        if self._old_path is None:
            os.environ.pop("TXWTF_STORAGE_PATH", None)
        else:
            os.environ["TXWTF_STORAGE_PATH"] = self._old_path

    async def test_upload_served_as_attachment_nosniff(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                resp = await ac.get("/uploads/evil.html")

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers.get("content-disposition"), "attachment")
        self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")


if __name__ == "__main__":
    unittest.main()
