"""Federated authentication: identity brokering across instances.

Boots two complete tx.wtf applications in one process -- ``alpha.example`` (the
broker, which faces relying parties) and ``beta.example`` (a user's home
instance) -- cross-registers them as trusted peers, and drives a real delegated
login end to end over in-process ASGI transport:

    RP -> alpha /oauth/authorize
       alpha -> beta /oauth/authorize   (alpha is an RP of beta; PKCE + nonce)
       beta  -> alpha /federation/auth/callback
       alpha -> beta /oauth/token, ID token verified against beta's JWKS
       alpha: (iss, sub) -> FederatedIdentity -> shadow user -> local session

What it verifies (docs/roadmap/FEDERATED_AUTH.md):

* **Bootstrap** -- a peer obtains client credentials over the signed S2S
  channel, and a peer below the federated-auth trust floor cannot.
* **Redirect containment** -- a peer may not register a redirect URI on a
  domain it does not control.
* **The delegated login** -- a user who exists ONLY on beta signs in through
  alpha and lands on a shadow account bound to ``(beta.example, sub)``.
* **Subject uniqueness** -- the bug this feature exists to fix: two users with
  the same local row id on two instances get different ``sub`` values, and a
  brokered subject is domain-qualified whatever the local format setting says.
* **Group policy** -- beta's ``root`` grants nothing on alpha by default, is
  granted only when explicitly mapped, and a deny list beats a mapping.
* **Replay** -- a callback cannot be used twice, and an unknown state is
  refused.
* **Shadow accounts** -- cannot be signed into with a password locally.
* **Revocation** -- suspending the peer ends brokered sessions.
"""

import asyncio
import inspect
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select
from werkzeug.security import generate_password_hash

import txwtf.core
from txwtf.api import create_app
from txwtf.core import fed_auth
from txwtf.core import federation as fed
from txwtf.core import oidc_flow
from txwtf.core import scrip
from txwtf.core.codes import ErrorCode
from txwtf.core.db import ensure_system_user, get_session, init_db, reset_db
from txwtf.core.errors import FederationError
from txwtf.core.events import MemoryBackend, init_event_bus, is_event_bus_initialized
from txwtf.core.model import (
    FederatedAuthGroupPolicy,
    FederatedAuthProvider,
    FederatedIdentity,
    FederatedPeerStatus,
    FederationPeeringPolicy,
    GlobalSettings,
    Group,
    GroupAssociation,
    OIDCClient,
    OIDCSigningKey,
    User,
)
from txwtf.core.oidc import get_active_signing_key
from txwtf.core.oidc_subject import set_subject_format, user_subject

JWT_SECRET = "federated-auth-test-secret"
BOB_PASSWORD = "Sup3rSecret!"

_FEDAUTH_DIR = tempfile.mkdtemp(prefix="txwtf_fedauth_")


def _db_path(name: str) -> str:
    return os.path.join(_FEDAUTH_DIR, "fedauth_" + name.replace(".", "_") + ".db")


def _asyncio_debug() -> bool:
    """Mirror conftest's ``_disable_forced_asyncio_debug_mode`` policy.

    This class opens its own event loop (see ``setUpClass``) and bypasses
    ``IsolatedAsyncioTestCase.run`` entirely, so conftest's patch of the
    per-test loop setup never applies to it. Reproduce the same decision here
    so the mesh runs under the same loop debug setting as every other test in
    the suite: debug ON everywhere except Windows, overridable with
    ``TXWTF_ASYNCIO_DEBUG``.
    """
    forced = os.environ.get("TXWTF_ASYNCIO_DEBUG")
    if forced in ("0", "1"):
        return forced == "1"
    return sys.platform != "win32"


class _Domain:
    """One in-process instance: app + engine + ASGI client.

    ``engine`` is the application's OWN engine (``app._engine``), not a second
    one over the same file. The per-test reset drops and recreates the schema,
    and it has to be the engine the running app serves from -- a second engine
    would make "which one did the wipe go through" a live question for no gain,
    and under an in-memory URL it would not even be the same database.
    """

    def __init__(self, name: str):
        self.name = name
        self.db_url = "sqlite+aiosqlite:///" + _db_path(name)
        self.app = None
        self.engine = None
        self._lm = None
        self.client = None


class FederatedAuthTest(unittest.IsolatedAsyncioTestCase):
    """Two-instance broker mesh, booted ONCE for the whole class.

    Booting the pair per test cost two full application lifespans per test
    method -- ~10s of setup inside ~30s tests, 100 boots for this file -- and
    was enough on its own to push the unit lane from ~55 minutes past 4.5
    hours. The mesh is now stood up once and every test starts from a schema
    wipe instead (see :meth:`_reset_mesh`).

    The isolation contract is deliberately blunt: **the reset drops and
    recreates both schemas**. Nothing is preserved and nothing is selectively
    truncated, so no row -- user, peer, provider, OIDC client, consent,
    authorization code or session -- can survive into the next test. That
    matters more here than the speed does: several tests below assert only
    "this raised ``FederationError``" or "status >= 400", which a quietly
    broken S2S channel satisfies exactly as well as the behaviour under test.
    A partial reset would turn those green and meaningless. A full wipe cannot,
    and :meth:`_assert_clean_mesh` fails the harness loudly if the re-seed that
    follows the wipe is ever incomplete.
    """

    # The unit lane's --timeout=120 stays lifted. The per-test cost is now a
    # schema reset rather than two lifespans, but the class boot is charged to
    # whichever test a worker runs first -- and under `-n N --dist load` the
    # class is split across workers, so that is one test PER WORKER, not one
    # overall. Boot count is therefore between 1 and N, decided by how xdist
    # happens to chunk the queue rather than by anything this file controls.
    # 600, not 300: this lane now runs under a coverage tracer measured at
    # 2.4-3.2x on this suite, and these mesh tests boot whole applications, so
    # they moved closest to the cap. test_federation_failover -- which inherits
    # this marker -- blew 300s in CI run 34372313532 for exactly that reason.
    # Recorded as debt rather than a fix: the honest answer is that booting a
    # full app per test is too expensive to sit in the fast lane at all, and a
    # bigger number only buys room.
    pytestmark = pytest.mark.timeout(600)

    BROKER = "alpha.example"
    HOME = "beta.example"
    MESH_TRUST = Decimal("0.85")

    # Class-scoped state: the one event loop, the two booted domains, and the
    # RSA signing key each lifespan seeded (re-inserted after every wipe).
    _loop = None
    domains = None
    _oidc_keys = None

    # -- one event loop for the whole class --------------------------------
    #
    # ``IsolatedAsyncioTestCase`` has no ``asyncSetUpClass``, and it cannot
    # usefully have one: its ``run()`` builds a fresh event loop around EVERY
    # test method and closes it afterwards, while ``setUpClass`` runs outside
    # any loop at all. An app booted that way would have its lifespan tasks,
    # its asyncio primitives and its aiosqlite futures bound to a loop the
    # tests never run on, and ``LifespanManager.__aexit__`` from a later loop
    # raises "Event loop is closed".
    #
    # So the class owns the loop instead of the method. ``run()`` below
    # bypasses ``IsolatedAsyncioTestCase.run`` and drives each test on the
    # class's loop, which ``setUpClass``/``tearDownClass`` also drive
    # synchronously via ``_run_on_class_loop(...)``. The apps, the engines, the
    # lifespans and all 50 tests therefore live on exactly one event loop --
    # fewer loops than the per-test boot had, not more.
    #
    # Deliberately NO version-specific code: the private hooks that manage the
    # per-test loop differ between 3.10 and 3.11+ (that mismatch is what broke
    # CI on 3.10), so this bypasses both pairs rather than branching on them.
    # See the comment in ``run()``.

    def run(self, result=None):
        # NOT super().run(): that is IsolatedAsyncioTestCase.run, which builds
        # a per-test event loop and then CLOSES it, cancelling every task on it
        # -- including the two lifespans booted in setUpClass. Go straight to
        # TestCase.run and supply the class's loop ourselves.
        #
        # This deliberately touches no version-specific unittest internals.
        # 3.10 and 3.11+ manage that per-test loop through different private
        # hooks (_setupAsyncioLoop/_tearDownAsyncioLoop vs
        # _setupAsyncioRunner/_tearDownAsyncioRunner), and bypassing run()
        # means neither pair is ever reached -- nor is either __del__, which
        # each guard on an attribute __init__ set to None and nothing here
        # sets. The only internals used are _callSetUp / _callTestMethod /
        # _callTearDown / _callCleanup: same names, same signatures, same call
        # sites in Lib/unittest/case.py on every version this project supports.
        loop = type(self)._loop
        assert loop is not None, "setUpClass did not open the class loop"
        # Another module's test (xdist interleaves them) will have installed
        # and then closed its own loop since, so re-install ours: any
        # sync-context get_event_loop() in the app or its libraries must not
        # find a closed foreign loop.
        asyncio.set_event_loop(loop)
        self._start_consumer(loop)
        try:
            return unittest.TestCase.run(self, result)
        finally:
            self._stop_consumer(loop)

    # -- one task per test, so asyncSetUp/test/asyncTearDown share a Context
    #
    # Stock unittest gets this from a per-test consumer task (3.10) or by
    # passing a saved contextvars.Context to Runner.run (3.11+). Reproduce the
    # consumer: it is plain asyncio and behaves identically on both.

    async def _consumer(self, ready):
        self._queue = queue = asyncio.Queue()
        ready.set_result(None)
        while True:
            query = await queue.get()
            queue.task_done()
            if query is None:
                return
            fut, awaitable = query
            try:
                ret = await awaitable
                if not fut.cancelled():
                    fut.set_result(ret)
            except (SystemExit, KeyboardInterrupt):
                raise
            except BaseException as exc:  # noqa: BLE001
                if not fut.cancelled():
                    fut.set_exception(exc)

    def _start_consumer(self, loop):
        self._queue = None
        ready = loop.create_future()
        self._consumer_task = loop.create_task(self._consumer(ready))
        loop.run_until_complete(ready)

    def _stop_consumer(self, loop):
        if getattr(self, "_queue", None) is None:
            return
        # Reap this test's consumer: the loop outlives the test, so an
        # unreaped task would accumulate one per test.
        self._queue.put_nowait(None)
        loop.run_until_complete(self._queue.join())
        if not self._consumer_task.done():
            loop.run_until_complete(self._consumer_task)
        self._queue = None

    def _await(self, awaitable):
        loop = type(self)._loop
        fut = loop.create_future()
        self._queue.put_nowait((fut, awaitable))
        return loop.run_until_complete(fut)

    def _maybe_await(self, func, *args, **kwargs):
        ret = func(*args, **kwargs)
        return self._await(ret) if inspect.isawaitable(ret) else ret

    def _callSetUp(self):
        self.setUp()
        self._await(self.asyncSetUp())

    def _callTestMethod(self, method):
        self._maybe_await(method)

    def _callTearDown(self):
        self._await(self.asyncTearDown())
        self.tearDown()

    def _callCleanup(self, function, /, *args, **kwargs):
        # ``function`` is positional-only in the stdlib on every supported
        # version. Without the ``/`` a cleanup registered as
        # addCleanup(fn, function=...) would bind the keyword to this
        # parameter instead of forwarding it. Inert today -- nothing here
        # calls addCleanup -- but it is a divergence from the signature this
        # overrides, and the whole point of this harness is to depend only on
        # internals that are identical across 3.10/3.11/3.12.
        self._maybe_await(function, *args, **kwargs)

    @classmethod
    def setUpClass(cls):
        cls.domains = {}
        cls._oidc_keys = {}
        cls._loop = asyncio.new_event_loop()
        cls._loop.set_debug(_asyncio_debug())
        asyncio.set_event_loop(cls._loop)
        try:
            cls._run_on_class_loop(cls._boot_mesh())
        except BaseException:
            try:
                cls._run_on_class_loop(cls._shutdown_mesh())
            finally:
                cls._close_class_loop()
            raise

    @classmethod
    def _run_on_class_loop(cls, coro):
        """Drive a coroutine on the class loop from sync code."""
        asyncio.set_event_loop(cls._loop)
        return cls._loop.run_until_complete(cls._loop.create_task(coro))

    @classmethod
    def _close_class_loop(cls):
        loop, cls._loop = cls._loop, None
        if loop is None:
            return

        # Every await here is bounded, deliberately. pytest-timeout arms a
        # ONE-SHOT signal.setitimer: once it fires nothing re-arms it, so
        # whatever setUpClass's `except BaseException:` path runs afterwards is
        # completely untimed no matter what --timeout the lane passes. Measured:
        # a setUpClass sleeping 30s with a 25s except-handler under --timeout=5
        # reports "30.03s setup" and burns 32s wall -- 6x the cap.
        #
        # That is the shape of the 5-hour stall in CI run 34328250843.
        # shutdown_default_executor() is an unbounded join on the default thread
        # pool, so a single wedged aiosqlite thread there hangs the worker
        # forever. Raising the per-test timeout would not have helped: this
        # class was already running at 300s via its own marker when it stalled.
        #
        # asyncio.wait_for rather than the native timeout= kwarg, because
        # shutdown_default_executor() only gained timeout= in 3.12 and CI is 3.10.
        def _bounded(coro, secs, what):
            try:
                loop.run_until_complete(asyncio.wait_for(coro, secs))
            except BaseException:  # noqa: BLE001
                # Teardown must never mask the original failure nor block the
                # worker. Losing a clean shutdown beats losing the lane.
                logging.getLogger(__name__).warning(
                    "class-loop teardown: %s did not finish in %ss", what, secs
                )

        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                _bounded(
                    asyncio.gather(*pending, return_exceptions=True),
                    30,
                    "pending-task cancellation",
                )
            _bounded(loop.shutdown_asyncgens(), 30, "shutdown_asyncgens")
            _bounded(loop.shutdown_default_executor(), 30, "shutdown_default_executor")
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    @classmethod
    def tearDownClass(cls):
        if cls._loop is None:
            return
        try:
            cls._run_on_class_loop(cls._shutdown_mesh())
        finally:
            cls._close_class_loop()

    # -- class-scoped boot / shutdown --------------------------------------

    @classmethod
    async def _boot_mesh(cls):
        for name in (cls.BROKER, cls.HOME):
            cls._wipe_files(name)
        for name in (cls.BROKER, cls.HOME):
            await cls._start(name)

    @classmethod
    async def _shutdown_mesh(cls):
        fed_auth.reset_state()
        for d in list((cls.domains or {}).values()):
            if d.client is not None:
                await d.client.aclose()
            if d._lm is not None:
                await d._lm.__aexit__(None, None, None)
            # d.engine IS app._engine; the lifespan's shutdown disposes it.
        if cls.domains is not None:
            cls.domains.clear()
        for name in (cls.BROKER, cls.HOME):
            cls._wipe_files(name)

    @staticmethod
    def _wipe_files(name: str):
        """Delete a domain's SQLite files. Boot/shutdown only.

        Never between tests: the app's engine outlives the test now, and
        removing the file under a live engine leaves the next connection
        opening an empty, schema-less database -- "no such table" from inside a
        route handler. Between tests the schema is dropped through the engine
        instead (:meth:`_reset_mesh`).
        """
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(_db_path(name) + suffix)
            except (FileNotFoundError, OSError):
                pass

    @classmethod
    async def _start(cls, name: str):
        d = _Domain(name)
        d.app = create_app(
            db_url=d.db_url,
            use_null_pool=True,
            jwt_secret=JWT_SECRET,
            disable_background_jobs=True,
        )
        # 60s was inherited from the per-test-boot version, where the ~100
        # boots were spread thinly across the run and never overlapped. With a
        # per-class boot they bunch: under `-n 8` every worker boots its own
        # two-app mesh the moment it first reaches a test in this class, so up
        # to 16 FastAPI startups land at once. On an idle 32-core box that is
        # invisible; on the CI host, where the unit lane and the Playwright
        # lane run as two runner agents on the SAME machine (catx-03-txwtf and
        # catx-03-org), it is not -- a startup that normally takes ~10s can
        # exceed 60s, setUpClass raises, and because the boot is now shared,
        # ALL 50 tests on that worker error instead of one.
        d._lm = LifespanManager(d.app, startup_timeout=300, shutdown_timeout=120)
        await d._lm.__aenter__()
        # app._engine is attached at the END of lifespan startup, so this must
        # come after __aenter__.
        d.engine = d.app._engine
        cls.domains[name] = d
        # Snapshot the RSA key the lifespan seeded. The per-test wipe drops the
        # oidc_signing_key row, and letting it be re-created lazily would pay a
        # ~100-300ms RSA-2048 keygen per domain per test -- most of the win,
        # spent again -- and hand each test a different kid. Re-inserting this
        # one keeps the cost at zero and the JWKS stable.
        async with get_session(d.engine) as s:
            record = await get_active_signing_key(s)
            cls._oidc_keys[name] = (
                record.kid,
                record.private_pem,
                record.algorithm,
            )

    # -- per-test lifecycle ------------------------------------------------

    async def asyncSetUp(self):
        await self._reset_mesh()

    async def asyncTearDown(self):
        # Leave no transport installed between tests: without one, fed_auth
        # falls back to _default_transport and opens a REAL socket to
        # alpha.example. asyncSetUp always reinstalls it before a test runs.
        fed_auth.reset_state()

    async def _reset_mesh(self):
        """Return both instances to the state the old per-test boot produced.

        Order is load-bearing; each step exists because something the previous
        step destroyed does not come back on its own.
        """
        # 1. conftest's autouse _reset_global_singletons nulled the event bus
        #    after the previous test, and get_event_bus() RAISES rather than
        #    returning None. Under a per-test boot the next lifespan built
        #    another one; nothing does now. No federated-auth path publishes
        #    today, so this is pre-emptive -- but the day one does, the
        #    alternative is 49 of 50 tests failing with an unrelated-looking
        #    RuntimeError from inside a route. Build a fresh bus rather than
        #    restoring a saved one: under xdist another module's app shutdown
        #    can stop the bus this class booted with.
        if not is_event_bus_initialized():
            await init_event_bus(backend=MemoryBackend())

        # 2. Wipe both schemas THROUGH THE LIVE APP ENGINE. reset_db is
        #    drop-only by contract, so init_db and ensure_system_user must
        #    follow it -- get_session() defaults to the reserved id-0
        #    __system__ principal, and without that row every internal write is
        #    against a user that does not exist.
        for d in self.domains.values():
            await reset_db(d.engine)
            await init_db(d.engine)
            await ensure_system_user(d.engine)

        # 3. Re-seed what the wipe destroyed but only the lifespan creates.
        for name, d in self.domains.items():
            async with get_session(d.engine) as s:
                kid, pem, algorithm = self._oidc_keys[name]
                s.add(OIDCSigningKey(kid=kid, private_pem=pem, algorithm=algorithm))
                await s.commit()
                # The lifespan turns deliverability checking OFF; the code
                # default is ON, so skipping this would put live DNS/MX lookups
                # back inside register_user -- slow here, a hard failure on a
                # network-isolated runner.
                await txwtf.core.set_setting(s, "email_validate_deliv_enabled", 0)
                # authorize_database_session fails OPEN (root for everyone)
                # while there are no groups AND no real users. The lifespan's
                # seeds are what keep that window from ever existing.
                await txwtf.core.get_default_group(s)
                await txwtf.core.get_or_create_admin_group(s)
                # Federation posture -- byte for byte what _start() used to do.
                await fed.set_local_domain(s, name)
                await fed.set_federation_enabled(s, True)
                await fed.get_or_create_signing_key(s)
                await fed_auth.set_auth_enabled(s, True)

        # 4. Peer rows hold the OTHER domain's Ed25519 public key, and step 3
        #    minted fresh keypairs, so the mesh must be rebuilt. A stale mesh
        #    does not merely fail: a failed signature verification DEMOTES the
        #    peer's trust, and several tests below would pass anyway.
        await self._mesh()

        # 5. Fresh cookie jars. A wipe already makes an old session cookie
        #    inert (it is validated against an AuthorizedSession row, not just
        #    its signature), but _sign_in_at_home takes a 302 shortcut whenever
        #    a live session and a recorded consent exist -- and the peer's
        #    client_id is derived from its domain, so it is identical every
        #    test. New clients keep the password form, the CSRF double-submit
        #    and the consent screen on the exercised path in every test rather
        #    than only the first. They are pure ASGI wrappers; this is free.
        for d in self.domains.values():
            if d.client is not None:
                await d.client.aclose()
            d.client = AsyncClient(
                transport=ASGITransport(app=d.app),
                base_url="https://" + d.name,
            )

        # 6. Route the broker's outbound HTTP back in-process. This is a module
        #    global and asyncTearDown cleared it; it also has to be re-bound to
        #    THIS instance, because unittest builds a new TestCase per method
        #    and the transport is a bound method.
        fed_auth.set_transport(self._transport)

        await self._assert_clean_mesh()

    async def _assert_clean_mesh(self):
        """Fail loudly if a reset ever leaves the mesh half-built.

        The failure mode this guards against is not a crash. Tests here that
        assert only ``assertRaises(FederationError)`` or ``status >= 400``
        would pass just as happily against a mesh whose signatures no longer
        verify, and ``test_untrusted_peer_cannot_bootstrap`` -- which checks
        for the generic "refused client registration" message -- would become a
        tautology. Asserting the invariants the reset is supposed to establish
        turns that into a red harness instead of a green suite proving nothing.
        """
        pubs = {}
        for name, d in self.domains.items():
            async with get_session(d.engine) as s:
                _priv, pubs[name] = await fed.get_or_create_signing_key(s)

        for name, d in self.domains.items():
            other = self.HOME if name == self.BROKER else self.BROKER
            async with get_session(d.engine) as s:
                self.assertEqual(await fed.get_local_domain(s), name)
                self.assertTrue(
                    await fed_auth.is_auth_enabled(s),
                    f"{name}: federated auth was not re-enabled after the wipe",
                )
                peer = await fed.get_peer(s, other)
                self.assertIsNotNone(peer, f"{name}: no peer row for {other}")
                self.assertEqual(peer.status, FederatedPeerStatus.ACTIVE)
                self.assertEqual(peer.effective_trust, self.MESH_TRUST)
                # The one that matters: a peer holding a stale public key
                # cannot verify a signed S2S call, and the tests that would
                # notice assert only that *something* was refused.
                self.assertEqual(
                    peer.public_key,
                    pubs[other],
                    f"{name}: peer key for {other} is stale -- S2S cannot verify",
                )
                # And nothing from the previous test survived.
                self.assertEqual(
                    [u.username for u in (await s.exec(select(User))).all()],
                    ["__system__"],
                    f"{name}: user rows leaked across tests",
                )
                self.assertEqual(
                    list((await s.exec(select(FederatedAuthProvider))).all()),
                    [],
                    f"{name}: provider rows leaked across tests",
                )
                self.assertEqual(
                    list((await s.exec(select(OIDCClient))).all()),
                    [],
                    f"{name}: OIDC client rows leaked across tests",
                )

    async def _mesh(self):
        keys = {}
        for name, d in self.domains.items():
            async with get_session(d.engine) as s:
                _priv, pub = await fed.get_or_create_signing_key(s)
            keys[name] = (pub, fed.build_key_id(name, pub))
        for a_name, a in self.domains.items():
            async with get_session(a.engine) as s:
                for b_name in self.domains:
                    if b_name == a_name:
                        continue
                    pub, key_id = keys[b_name]
                    await fed.add_peer(
                        s,
                        b_name,
                        base_trust=self.MESH_TRUST,
                        status=FederatedPeerStatus.ACTIVE,
                        peering_policy=FederationPeeringPolicy.PUSH_PULL,
                        federation_base_url="https://" + b_name + "/federation",
                        public_key=pub,
                        public_key_id=key_id,
                        do_commit=False,
                    )
                await s.commit()

    # -- in-process transport ---------------------------------------------

    async def _transport(
        self,
        method,
        url,
        *,
        headers=None,
        params=None,
        data=None,
        content=None,
        timeout=10.0,
    ):
        """Route a broker HTTP call to the target domain's ASGI client.

        Stands in for the real network exactly where ``fed_auth`` would open a
        socket, so discovery, JWKS, client registration and the token exchange
        all travel the genuine request/response path -- including the raw
        signed body, which must arrive byte-identical for the detached
        signature to verify.
        """
        parsed = urlparse(url)
        client = self.domains[parsed.hostname].client
        kwargs = {"headers": headers, "params": params}
        if content is not None:
            kwargs["content"] = content
        elif data is not None:
            kwargs["data"] = data
        resp = await client.request(method.upper(), parsed.path, **kwargs)
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = {}
        return resp.status_code, body if isinstance(body, dict) else {"data": body}

    # -- helpers -----------------------------------------------------------

    def _d(self, name):
        return self.domains[name]

    async def _mk_user(self, name, username, password=None, groups=()):
        d = self._d(name)
        async with get_session(d.engine) as s:
            with scrip._root_context(s):
                user = User(
                    username=username,
                    password=generate_password_hash(password or BOB_PASSWORD),
                    name=username.title(),
                    email=username + "@" + name,
                    email_verified=True,
                )
                s.add(user)
                await s.commit()
                await s.refresh(user)
                for group_name in groups:
                    group = (
                        await s.exec(select(Group).where(Group.name == group_name))
                    ).first()
                    if group is None:
                        group = Group(name=group_name, desc=group_name)
                        s.add(group)
                        await s.flush()
                    s.add(GroupAssociation(group_id=group.id, user_id=user.id))
                await s.commit()
            return user.id

    async def _enable_provisioning(self, name="alpha.example", mode="auto"):
        async with get_session(self._d(name).engine) as s:
            await fed_auth.set_provisioning(s, mode)

    async def _bootstrap_provider(self):
        """Have the broker obtain client credentials at the home instance."""
        async with get_session(self._d(self.BROKER).engine) as s:
            return await fed_auth.register_with_peer(s, self.HOME)

    @staticmethod
    def _csrf(html: str) -> str:
        match = re.search(r'name="csrf_token" value="([^"]+)"', html)
        assert match, "no csrf_token in rendered form"
        return match.group(1)

    @staticmethod
    def _hidden(html: str) -> dict:
        """Scrape a rendered form's hidden fields, as a browser would resubmit."""
        return {
            name: value
            for name, value in re.findall(
                r'<input type="hidden" name="([^"]+)" value="([^"]*)">', html
            )
        }

    async def _sign_in_at_home(self, authorize_url: str, username="bob"):
        """Drive the browser leg at the home instance; return the callback URL.

        A second delegated login reaches the home instance with a live session
        cookie and consent already on record, so the authorization endpoint
        redirects straight back rather than rendering a login form -- exactly as
        it would for a real returning user.
        """
        home = self._d(self.HOME).client
        parsed = urlparse(authorize_url)
        resp = await home.get(parsed.path + "?" + parsed.query, follow_redirects=False)
        if resp.status_code == 302:
            return resp.headers["location"]
        self.assertEqual(resp.status_code, 200, resp.text)

        form = self._hidden(resp.text)
        form["csrf_token"] = self._csrf(resp.text)
        form["username"] = username
        form["password"] = BOB_PASSWORD
        resp = await home.post("/oauth/authorize/login", data=form)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("Authorize", resp.text)

        decision = self._hidden(resp.text)
        decision["csrf_token"] = self._csrf(resp.text)
        decision["decision"] = "approve"
        resp = await home.post(
            "/oauth/authorize/decision", data=decision, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302, resp.text)
        return resp.headers["location"]

    async def _delegated_login(self, username="bob", mode="app", return_to=None):
        """Run a complete delegated login and return the broker's response."""
        async with get_session(self._d(self.BROKER).engine) as s:
            url, _row = await fed_auth.begin_auth(
                s, self.HOME, mode=mode, return_to=return_to
            )
        callback = await self._sign_in_at_home(url, username=username)
        parsed = urlparse(callback)
        return await self._d(self.BROKER).client.get(
            parsed.path + "?" + parsed.query, follow_redirects=False
        )

    # ==================================================================
    # Bootstrap over the signed S2S channel
    # ==================================================================

    async def test_peer_bootstraps_client_credentials(self):
        provider = await self._bootstrap_provider()

        self.assertEqual(provider.domain, self.HOME)
        self.assertEqual(provider.issuer, "https://" + self.HOME)
        self.assertTrue(provider.client_secret)
        self.assertTrue(provider.auto_registered)

        # The home instance really registered a client for the broker, with a
        # redirect URI pointing back at the broker's callback.
        async with get_session(self._d(self.HOME).engine) as s:
            client = await oidc_flow.get_oidc_client(s, provider.client_id)
        self.assertIsNotNone(client)
        self.assertIn(
            f"https://{self.BROKER}{fed_auth.CALLBACK_PATH}",
            oidc_flow.client_redirect_uris(client),
        )

    async def test_bootstrap_is_idempotent_without_force(self):
        first = await self._bootstrap_provider()
        secret = first.client_secret
        second = await self._bootstrap_provider()
        # Re-asking would rotate the credential at the peer and sign every
        # brokered user out, so a provider that already holds one is reused.
        self.assertEqual(second.client_secret, secret)

    async def test_untrusted_peer_cannot_bootstrap(self):
        async with get_session(self._d(self.HOME).engine) as s:
            peer = await fed.get_peer(s, self.BROKER)
            peer.effective_trust = Decimal("0.10")  # below the 0.5 auth floor
            s.add(peer)
            await s.commit()

        with self.assertRaises(FederationError) as ctx:
            await self._bootstrap_provider()
        self.assertIn("refused client registration", str(ctx.exception.args[1]))

        # ...and the SAME call succeeds once the trust is restored. Without
        # this the assertion above is satisfied by any upstream refusal at all
        # -- an unsigned request, a stale peer key, a 404 -- so it would keep
        # passing against a mesh that had quietly stopped working.
        async with get_session(self._d(self.HOME).engine) as s:
            peer = await fed.get_peer(s, self.BROKER)
            peer.effective_trust = self.MESH_TRUST
            s.add(peer)
            await s.commit()
        self.assertTrue((await self._bootstrap_provider()).client_secret)

    async def test_federated_auth_disabled_refuses_bootstrap(self):
        async with get_session(self._d(self.HOME).engine) as s:
            await fed_auth.set_auth_enabled(s, False)
        with self.assertRaises(FederationError):
            await self._bootstrap_provider()

        # A bare assertRaises here is satisfied by ANY federation failure, so
        # pair it with the positive case: re-enable and the same bootstrap
        # goes through. That is what makes this a test of the switch rather
        # than of whether the channel happens to be working.
        async with get_session(self._d(self.HOME).engine) as s:
            await fed_auth.set_auth_enabled(s, True)
        self.assertTrue((await self._bootstrap_provider()).client_secret)

    async def test_redirect_uri_must_belong_to_the_peer(self):
        """A peer may not be issued a redirect target it does not control."""
        async with get_session(self._d(self.HOME).engine) as s:
            with self.assertRaises(FederationError) as ctx:
                await fed_auth.issue_peer_client(
                    s,
                    self.BROKER,
                    redirect_uris=["https://evil.example/steal"],
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)

    async def test_plaintext_redirect_uri_is_refused(self):
        async with get_session(self._d(self.HOME).engine) as s:
            with self.assertRaises(FederationError):
                await fed_auth.issue_peer_client(
                    s,
                    self.BROKER,
                    redirect_uris=[f"http://{self.BROKER}/federation/auth/callback"],
                )

    async def test_descriptor_advertises_federated_auth(self):
        resp = await self._d(self.HOME).client.get("/.well-known/txwtf")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["federated_auth"]["enabled"])
        self.assertTrue(
            body["federated_auth"]["client_registration_endpoint"].endswith(
                fed_auth.CLIENT_REGISTRATION_PATH
            )
        )

    async def test_metadata_endpoint_reports_posture(self):
        resp = await self._d(self.HOME).client.get("/federation/auth/metadata")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["domain"], self.HOME)
        self.assertTrue(body["federated_auth_enabled"])
        self.assertEqual(body["issuer"], "https://" + self.HOME)

    # ==================================================================
    # The delegated login
    # ==================================================================

    async def test_user_from_peer_signs_in_through_broker(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()

        resp = await self._delegated_login()
        self.assertEqual(resp.status_code, 302, resp.text)
        self.assertIn("txwtf_oidc_session", resp.cookies)

        async with get_session(self._d(self.BROKER).engine) as s:
            shadow = (
                await s.exec(select(User).where(User.username == f"bob@{self.HOME}"))
            ).first()
            self.assertIsNotNone(shadow, "no shadow account was provisioned")
            self.assertEqual(shadow.home_domain, self.HOME)

            identity = (
                await s.exec(
                    select(FederatedIdentity).where(
                        FederatedIdentity.origin_domain == self.HOME
                    )
                )
            ).first()
            self.assertIsNotNone(identity)
            self.assertEqual(identity.user_id, shadow.id)
            self.assertEqual(identity.link_method, "auto")
            self.assertEqual(identity.remote_username, "bob")

        # The user exists ONLY on the home instance -- that is the whole point.
        async with get_session(self._d(self.BROKER).engine) as s:
            local_bob = (
                await s.exec(select(User).where(User.username == "bob"))
            ).first()
        self.assertIsNone(local_bob)

    async def test_provisioning_disabled_refuses_the_login(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        # provisioning defaults to "disabled"

        resp = await self._delegated_login()
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json()["error"], "access_denied")

    async def test_linked_only_authenticates_an_existing_local_account(self):
        """A user with accounts on both sides keeps ONE account here."""
        await self._mk_user(self.HOME, "bob")
        local_id = await self._mk_user(self.BROKER, "bob-local")
        provider = await self._bootstrap_provider()
        await self._enable_provisioning(mode="linked_only")

        # Find the subject the home instance will assert, and link it.
        async with get_session(self._d(self.HOME).engine) as s:
            bob = (await s.exec(select(User).where(User.username == "bob"))).first()
            remote_sub = await user_subject(s, bob)
        async with get_session(self._d(self.BROKER).engine) as s:
            await fed_auth.link_identity(s, self.HOME, remote_sub, local_id)

        resp = await self._delegated_login()
        self.assertEqual(resp.status_code, 302, resp.text)

        async with get_session(self._d(self.BROKER).engine) as s:
            identity = await fed_auth.get_identity(s, self.HOME, remote_sub)
            self.assertEqual(identity.user_id, local_id)
            self.assertEqual(identity.link_method, "linked")
            # No shadow account was created alongside the real one.
            shadows = (
                await s.exec(select(User).where(User.home_domain == self.HOME))
            ).all()
            self.assertEqual(list(shadows), [])

    async def test_linked_only_refuses_an_unlinked_identity(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning(mode="linked_only")

        resp = await self._delegated_login()
        self.assertEqual(resp.status_code, 403, resp.text)

    async def test_callback_state_is_single_use(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()

        async with get_session(self._d(self.BROKER).engine) as s:
            url, _row = await fed_auth.begin_auth(s, self.HOME, mode="app")
        callback = await self._sign_in_at_home(url)
        parsed = urlparse(callback)
        query = parsed.path + "?" + parsed.query

        first = await self._d(self.BROKER).client.get(query, follow_redirects=False)
        self.assertEqual(first.status_code, 302)

        replay = await self._d(self.BROKER).client.get(query, follow_redirects=False)
        self.assertEqual(replay.status_code, 400)
        self.assertIn("already used", replay.json()["error_description"])

    async def test_callback_rejects_unknown_state(self):
        resp = await self._d(self.BROKER).client.get(
            "/federation/auth/callback?code=abc&state=not-a-real-state",
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 400)

    async def test_callback_requires_state(self):
        resp = await self._d(self.BROKER).client.get(
            "/federation/auth/callback?code=abc", follow_redirects=False
        )
        self.assertEqual(resp.status_code, 400)

    async def test_return_to_may_not_be_an_absolute_url(self):
        """``return_to`` travels through a redirect chain; an absolute URL there
        is an open redirect with a fresh session cookie attached."""
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()

        resp = await self._delegated_login(return_to="https://evil.example/harvest")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"], "/")

    async def test_shadow_account_cannot_be_password_logged_in(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        login = await self._delegated_login()
        self.assertEqual(login.status_code, 302, login.text)

        # An unknown username is refused too, so without this the assertion
        # below would pass just as well if provisioning had silently failed and
        # there were no shadow account at all.
        async with get_session(self._d(self.BROKER).engine) as s:
            shadow = (
                await s.exec(select(User).where(User.username == f"bob@{self.HOME}"))
            ).first()
        self.assertIsNotNone(shadow, "precondition: a shadow account exists")

        resp = await self._d(self.BROKER).client.post(
            "/login", json={"username": f"bob@{self.HOME}", "password": BOB_PASSWORD}
        )
        self.assertNotEqual(resp.status_code, 200)

    # ==================================================================
    # Subject identifiers -- the collision bug this feature fixes
    # ==================================================================

    async def test_brokered_subject_is_domain_qualified_under_every_format(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        async with get_session(self._d(self.BROKER).engine) as s:
            # Even with the deployment on the legacy integer format, a brokered
            # identity is never representable as a bare local row id.
            await set_subject_format(s, "legacy")
            shadow = (
                await s.exec(select(User).where(User.home_domain == self.HOME))
            ).first()
            sub = await user_subject(s, shadow)
        self.assertTrue(sub.endswith("@" + self.HOME), sub)
        self.assertNotEqual(sub, str(shadow.id))

    async def test_same_row_id_on_two_instances_yields_different_subjects(self):
        """The bug: ``sub = str(user.id)`` means #1 on alpha == #1 on beta."""
        async with get_session(self._d(self.BROKER).engine) as s:
            await set_subject_format(s, "federated")
        async with get_session(self._d(self.HOME).engine) as s:
            await set_subject_format(s, "federated")

        alpha_id = await self._mk_user(self.BROKER, "sameid")
        beta_id = await self._mk_user(self.HOME, "sameid")
        self.assertEqual(alpha_id, beta_id, "precondition: identical row ids")

        async with get_session(self._d(self.BROKER).engine) as s:
            a_user = await s.get(User, alpha_id)
            a_sub = await user_subject(s, a_user)
        async with get_session(self._d(self.HOME).engine) as s:
            b_user = await s.get(User, beta_id)
            b_sub = await user_subject(s, b_user)

        self.assertNotEqual(a_sub, b_sub)
        self.assertTrue(a_sub.endswith("@" + self.BROKER))
        self.assertTrue(b_sub.endswith("@" + self.HOME))

    async def test_legacy_format_is_the_default(self):
        user_id = await self._mk_user(self.BROKER, "legacyuser")
        async with get_session(self._d(self.BROKER).engine) as s:
            # This test is about the DEFAULT, and three siblings above write
            # oidc.subject_format explicitly. Assert the row is genuinely
            # absent: without this the test would happily re-assert a value
            # some other test had set, and look identical while doing it.
            row = (
                await s.exec(
                    select(GlobalSettings).where(
                        GlobalSettings.var == "oidc.subject_format",
                        GlobalSettings.parent_id == None,  # noqa: E711
                    )
                )
            ).first()
            self.assertIsNone(row, "precondition: no subject format is configured")

            user = await s.get(User, user_id)
            self.assertEqual(await user_subject(s, user), str(user_id))

    async def test_per_client_subject_format_overrides_the_deployment(self):
        user_id = await self._mk_user(self.BROKER, "overrideuser")
        async with get_session(self._d(self.BROKER).engine) as s:
            client_id, _secret = await oidc_flow.register_oidc_client(
                s,
                client_name="modern rp",
                redirect_uris=["https://rp.example/cb"],
            )
            client = await oidc_flow.get_oidc_client(s, client_id)
            client.subject_format = "federated"
            s.add(client)
            await s.commit()

            user = await s.get(User, user_id)
            # Deployment stays on legacy for everyone else...
            self.assertEqual(await user_subject(s, user), str(user_id))
            # ...while this relying party sees a globally unique subject.
            scoped = await user_subject(s, user, client)
        self.assertTrue(scoped.endswith("@" + self.BROKER))

    async def test_subject_uuid_is_stable_across_calls(self):
        user_id = await self._mk_user(self.BROKER, "stable")
        async with get_session(self._d(self.BROKER).engine) as s:
            await set_subject_format(s, "uuid")
            user = await s.get(User, user_id)
            first = await user_subject(s, user)
        async with get_session(self._d(self.BROKER).engine) as s:
            user = await s.get(User, user_id)
            second = await user_subject(s, user)
        self.assertEqual(first, second)

    async def test_userinfo_marks_a_brokered_identity(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        async with get_session(self._d(self.BROKER).engine) as s:
            shadow = (
                await s.exec(select(User).where(User.home_domain == self.HOME))
            ).first()
            claims = await oidc_flow.build_userinfo(s, shadow, "openid profile")
        self.assertTrue(claims["federated"])
        self.assertEqual(claims["home_domain"], self.HOME)
        self.assertEqual(claims["preferred_username"], f"bob@{self.HOME}")

    # ==================================================================
    # Group policy -- "whose groups grant what here"
    # ==================================================================

    async def test_peer_root_grants_nothing_by_default(self):
        """A peer's ``root`` must not make anyone an admin here."""
        await self._mk_user(self.HOME, "bob", groups=("root",))
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        groups = await self._broker_groups_of_shadow()
        self.assertNotIn("root", groups)
        self.assertIn("federated-users", groups)

    async def test_brokered_user_is_an_ordinary_user_by_default(self):
        """Out of the box a brokered account joins the deployment's default
        user group, the one every self-registered account joins, so its
        session can use the API like a local user's."""
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        resp = await self._delegated_login()
        self.assertEqual(resp.status_code, 302, resp.text)

        async with get_session(self._d(self.BROKER).engine) as s:
            user_group = await txwtf.core.get_default_user_group(s)
            self.assertEqual(
                await fed_auth.get_default_groups(s), [user_group, "federated-users"]
            )
        groups = await self._broker_groups_of_shadow()
        self.assertIn(user_group, groups)
        self.assertIn("federated-users", groups)

        # The broker session the delegated login minted works on the API.
        token = resp.cookies["txwtf_oidc_session"]
        me = await self._d(self.BROKER).client.get(
            "/user/", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["username"], f"bob@{self.HOME}")

    async def test_operator_can_withhold_the_default_user_group(self):
        """An explicit default_groups list replaces the default, and a
        provider's deny list removes the group for that peer alone."""
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        async with get_session(self._d(self.BROKER).engine) as s:
            user_group = await txwtf.core.get_default_user_group(s)
            row = await fed_auth.get_provider(s, self.HOME)
            row.group_policy_json = json.dumps({"deny": [user_group]})
            s.add(row)
            await s.commit()
        await self._delegated_login()
        groups = await self._broker_groups_of_shadow()
        self.assertNotIn(user_group, groups)
        self.assertIn("federated-users", groups)

        async with get_session(self._d(self.BROKER).engine) as s:
            await fed_auth._fed_set(
                s, fed_auth._VAR_AUTH_DEFAULT_GROUPS, "federated-users"
            )
            self.assertEqual(await fed_auth.get_default_groups(s), ["federated-users"])

    async def test_mapped_group_is_granted(self):
        await self._mk_user(self.HOME, "bob", groups=("moderators",))
        provider = await self._bootstrap_provider()
        await self._enable_provisioning()
        async with get_session(self._d(self.BROKER).engine) as s:
            row = await fed_auth.get_provider(s, self.HOME)
            row.group_policy = FederatedAuthGroupPolicy.MAP
            row.group_policy_json = json.dumps(
                {"map": {"moderators": "peer-moderators"}}
            )
            s.add(row)
            await s.commit()

        await self._delegated_login()
        groups = await self._broker_groups_of_shadow()
        self.assertIn("peer-moderators", groups)
        self.assertNotIn("moderators", groups)

    async def test_deny_list_beats_the_mapping(self):
        await self._mk_user(self.HOME, "bob", groups=("root",))
        await self._bootstrap_provider()
        await self._enable_provisioning()
        async with get_session(self._d(self.BROKER).engine) as s:
            row = await fed_auth.get_provider(s, self.HOME)
            row.group_policy = FederatedAuthGroupPolicy.MAP
            row.group_policy_json = json.dumps(
                {"map": {"root": "root"}, "deny": ["root"]}
            )
            s.add(row)
            await s.commit()

        await self._delegated_login()
        groups = await self._broker_groups_of_shadow()
        self.assertNotIn("root", groups)

    async def test_mirror_requires_very_high_trust(self):
        """Mirroring is for single-operator meshes; 0.85 is not enough."""
        await self._mk_user(self.HOME, "bob", groups=("editors",))
        await self._bootstrap_provider()
        await self._enable_provisioning()
        async with get_session(self._d(self.BROKER).engine) as s:
            row = await fed_auth.get_provider(s, self.HOME)
            row.group_policy = FederatedAuthGroupPolicy.MIRROR
            s.add(row)
            await s.commit()

        await self._delegated_login()
        groups = await self._broker_groups_of_shadow()
        self.assertNotIn("editors", groups)

    async def test_mirror_applies_at_full_trust(self):
        await self._mk_user(self.HOME, "bob", groups=("editors",))
        await self._bootstrap_provider()
        await self._enable_provisioning()
        async with get_session(self._d(self.BROKER).engine) as s:
            row = await fed_auth.get_provider(s, self.HOME)
            row.group_policy = FederatedAuthGroupPolicy.MIRROR
            s.add(row)
            peer = await fed.get_peer(s, self.HOME)
            peer.effective_trust = Decimal("1.0")
            s.add(peer)
            await s.commit()

        await self._delegated_login()
        groups = await self._broker_groups_of_shadow()
        self.assertIn("editors", groups)

    async def _broker_groups_of_shadow(self):
        async with get_session(self._d(self.BROKER).engine) as s:
            shadow = (
                await s.exec(select(User).where(User.home_domain == self.HOME))
            ).first()
            self.assertIsNotNone(shadow, "expected a shadow account")
            rows = (
                await s.exec(
                    select(Group.name)
                    .join(GroupAssociation, GroupAssociation.group_id == Group.id)
                    .where(GroupAssociation.user_id == shadow.id)
                )
            ).all()
            return [r if isinstance(r, str) else r[0] for r in rows]

    # ==================================================================
    # Email trust
    # ==================================================================

    async def test_email_verified_is_downgraded_below_the_trust_floor(self):
        """A peer's word that an address is verified is only as good as our
        trust in the peer. The mesh's 0.85 clears the 0.7 email floor, so the
        peer is demoted first to exercise the downgrade."""
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        async with get_session(self._d(self.BROKER).engine) as s:
            peer = await fed.get_peer(s, self.HOME)
            peer.effective_trust = Decimal("0.55")  # below the 0.7 email floor
            s.add(peer)
            await s.commit()

        await self._delegated_login()
        async with get_session(self._d(self.BROKER).engine) as s:
            identity = (
                await s.exec(
                    select(FederatedIdentity).where(
                        FederatedIdentity.origin_domain == self.HOME
                    )
                )
            ).first()
        self.assertEqual(identity.remote_email, f"bob@{self.HOME}")
        self.assertFalse(identity.remote_email_verified)

    async def test_email_verified_is_honoured_above_the_trust_floor(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()

        await self._delegated_login()
        async with get_session(self._d(self.BROKER).engine) as s:
            identity = (
                await s.exec(
                    select(FederatedIdentity).where(
                        FederatedIdentity.origin_domain == self.HOME
                    )
                )
            ).first()
        self.assertTrue(identity.remote_email_verified)

    # ==================================================================
    # Revocation
    # ==================================================================

    async def test_suspending_the_peer_ends_brokered_sessions(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        async with get_session(self._d(self.BROKER).engine) as s:
            await fed.set_peer_status(s, self.HOME, FederatedPeerStatus.SUSPENDED)
            provider = await fed_auth.get_provider(s, self.HOME)
            self.assertFalse(provider.enabled)

            from txwtf.core.model import AuthorizedSession

            shadow = (
                await s.exec(select(User).where(User.home_domain == self.HOME))
            ).first()
            live = (
                await s.exec(
                    select(AuthorizedSession).where(
                        AuthorizedSession.user_id == shadow.id,
                        AuthorizedSession.active == True,  # noqa: E712
                    )
                )
            ).all()
        self.assertEqual(list(live), [], "a suspended peer's sessions must end")

    async def test_disabled_identity_cannot_sign_in_again(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        async with get_session(self._d(self.BROKER).engine) as s:
            identity = (
                await s.exec(
                    select(FederatedIdentity).where(
                        FederatedIdentity.origin_domain == self.HOME
                    )
                )
            ).first()
            identity.enabled = False
            s.add(identity)
            await s.commit()

        resp = await self._delegated_login()
        self.assertEqual(resp.status_code, 403, resp.text)

    # ==================================================================
    # Back-channel logout (inbound from the home instance)
    # ==================================================================

    async def _logout_token(self, claims_override=None):
        """Mint a logout token at the home instance for the broker's client."""
        async with get_session(self._d(self.BROKER).engine) as s:
            provider = await fed_auth.get_provider(s, self.HOME)
            client_id = provider.client_id
        async with get_session(self._d(self.HOME).engine) as s:
            bob = (await s.exec(select(User).where(User.username == "bob"))).first()
            if claims_override is None:
                return await oidc_flow.create_logout_token(s, client_id, bob.id)
            # Hand-built variants (nonce present, wrong issuer, no event) that
            # create_logout_token would never produce.
            from txwtf.core.oidc import oidc_issuer

            now = int(datetime.now(timezone.utc).timestamp())
            claims = {
                "iss": await oidc_issuer(s),
                "aud": client_id,
                "iat": now,
                "exp": now + 120,
                "jti": "test-jti",
                "sub": await user_subject(s, bob),
                "events": {oidc_flow.BACKCHANNEL_LOGOUT_EVENT: {}},
            }
            claims.update(claims_override)
            return await oidc_flow.sign_id_token(s, claims)

    async def _live_shadow_sessions(self):
        from txwtf.core.model import AuthorizedSession

        async with get_session(self._d(self.BROKER).engine) as s:
            shadow = (
                await s.exec(select(User).where(User.home_domain == self.HOME))
            ).first()
            if shadow is None:
                return []
            rows = (
                await s.exec(
                    select(AuthorizedSession).where(
                        AuthorizedSession.user_id == shadow.id,
                        AuthorizedSession.active == True,  # noqa: E712
                    )
                )
            ).all()
            return list(rows)

    async def test_backchannel_logout_ends_the_brokered_session(self):
        """A logout at the user's home instance must end their session here.

        Otherwise "sign out" is instance-local and the broker keeps honouring a
        session for someone their home instance has already logged out.
        """
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()
        self.assertTrue(await self._live_shadow_sessions())

        token = await self._logout_token()
        resp = await self._d(self.BROKER).client.post(
            "/federation/auth/logout", data={"logout_token": token}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertGreaterEqual(resp.json()["sessions_ended"], 1)
        self.assertEqual(await self._live_shadow_sessions(), [])

    async def test_logout_token_carrying_a_nonce_is_refused(self):
        """OIDC Back-Channel Logout 1.0 2.4: a nonce means this is an ID token
        being replayed as a logout. Accepting one would let a captured login
        token be turned into a logout."""
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        token = await self._logout_token({"nonce": "should-not-be-here"})
        resp = await self._d(self.BROKER).client.post(
            "/federation/auth/logout", data={"logout_token": token}
        )
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertTrue(await self._live_shadow_sessions())

    async def test_logout_token_without_the_event_claim_is_refused(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        token = await self._logout_token({"events": {}})
        resp = await self._d(self.BROKER).client.post(
            "/federation/auth/logout", data={"logout_token": token}
        )
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertTrue(await self._live_shadow_sessions())

    async def test_logout_token_from_an_unknown_issuer_is_refused(self):
        """Anyone can reach this endpoint, so the issuer has to map to a
        provider we actually configured before the signature is considered."""
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        await self._delegated_login()

        token = await self._logout_token({"iss": "https://nowhere.example"})
        resp = await self._d(self.BROKER).client.post(
            "/federation/auth/logout", data={"logout_token": token}
        )
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertTrue(await self._live_shadow_sessions())

    async def test_logout_requires_a_token(self):
        resp = await self._d(self.BROKER).client.post(
            "/federation/auth/logout", data={}
        )
        self.assertEqual(resp.status_code, 400, resp.text)

    async def test_malformed_logout_token_is_refused(self):
        await self._bootstrap_provider()
        resp = await self._d(self.BROKER).client.post(
            "/federation/auth/logout", data={"logout_token": "not-a-jwt"}
        )
        self.assertGreaterEqual(resp.status_code, 400, resp.text)

    # ==================================================================
    # Credential lifecycle and upstream resilience
    # ==================================================================

    async def test_re_registration_rotates_the_credential_in_place(self):
        """Asking again means the peer lost its secret, so the old one dies.

        The client_id is derived from the domain, so a second ask updates one
        registration rather than accumulating stale clients -- but the secret
        genuinely rotates, which is what makes a lost credential harmless.
        """
        async with get_session(self._d(self.HOME).engine) as s:
            first = await fed_auth.issue_peer_client(s, self.BROKER)
        async with get_session(self._d(self.HOME).engine) as s:
            second = await fed_auth.issue_peer_client(s, self.BROKER)

        self.assertEqual(first["client_id"], second["client_id"])
        self.assertNotEqual(first["client_secret"], second["client_secret"])

        # Exactly one client exists for this peer, not two.
        async with get_session(self._d(self.HOME).engine) as s:
            from txwtf.core.model import OIDCClient

            rows = (
                await s.exec(
                    select(OIDCClient).where(OIDCClient.client_id == first["client_id"])
                )
            ).all()
        self.assertEqual(len(list(rows)), 1)

    async def test_upstream_id_token_with_a_mismatched_nonce_is_refused(self):
        """The nonce binds the ID token to the request we started.

        Without this check a token minted for a different authorization could
        be replayed into our callback.
        """
        await self._mk_user(self.HOME, "bob")
        provider = await self._bootstrap_provider()

        async with get_session(self._d(self.HOME).engine) as s:
            bob = (await s.exec(select(User).where(User.username == "bob"))).first()
            token = await oidc_flow.issue_id_token(
                s,
                bob,
                provider.client_id,
                "the-real-nonce",
                "openid",
                datetime.now(timezone.utc),
            )

        async with get_session(self._d(self.BROKER).engine) as s:
            row = await fed_auth.get_provider(s, self.HOME)
            # Right token, right issuer, right audience -- wrong nonce.
            with self.assertRaises(FederationError) as ctx:
                await fed_auth.verify_upstream_id_token(
                    s, row, token, "a-different-nonce"
                )
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthTokenInvalid
            )
            # The same token verifies when the nonce matches, proving the
            # rejection above is the nonce and not something incidental.
            claims = await fed_auth.verify_upstream_id_token(
                s, row, token, "the-real-nonce"
            )
        self.assertTrue(claims["sub"])

    async def test_discovery_falls_back_to_cache_when_the_peer_is_down(self):
        """A briefly unreachable peer must not break an in-flight login."""
        await self._bootstrap_provider()
        async with get_session(self._d(self.BROKER).engine) as s:
            provider = await fed_auth.get_provider(s, self.HOME)
            fresh = await fed_auth.provider_discovery(s, provider, force=True)
        self.assertEqual(fresh["issuer"], "https://" + self.HOME)

        async def _dead(*_args, **_kwargs):
            raise RuntimeError("peer is unreachable")

        fed_auth.set_transport(_dead)
        try:
            async with get_session(self._d(self.BROKER).engine) as s:
                provider = await fed_auth.get_provider(s, self.HOME)
                cached = await fed_auth.provider_discovery(s, provider, force=True)
        finally:
            fed_auth.set_transport(self._transport)
        self.assertEqual(cached["issuer"], fresh["issuer"])

    async def test_discovery_raises_when_down_with_no_cache(self):
        """With nothing cached there is no safe answer, so it must fail loudly
        rather than proceed against a half-known issuer."""
        await self._bootstrap_provider()

        async def _dead(*_args, **_kwargs):
            raise RuntimeError("peer is unreachable")

        fed_auth.set_transport(_dead)
        try:
            async with get_session(self._d(self.BROKER).engine) as s:
                provider = await fed_auth.get_provider(s, self.HOME)
                provider.discovery_json = None
                s.add(provider)
                await s.commit()
                with self.assertRaises(FederationError) as ctx:
                    await fed_auth.provider_discovery(s, provider, force=True)
        finally:
            fed_auth.set_transport(self._transport)
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthUpstreamError)

    async def test_updating_a_provider_invalidates_its_cached_discovery(self):
        """New credentials make anything cached about the old registration
        suspect, so the next call must re-fetch rather than trust it."""
        await self._bootstrap_provider()
        async with get_session(self._d(self.BROKER).engine) as s:
            provider = await fed_auth.get_provider(s, self.HOME)
            await fed_auth.provider_discovery(s, provider, force=True)
            self.assertIsNotNone(provider.discovery_fetched_at)

            updated = await fed_auth.upsert_provider(
                s,
                self.HOME,
                issuer="https://" + self.HOME,
                client_id="a-new-client-id",
                client_secret="a-new-secret",
                display_name="Renamed",
            )
        self.assertEqual(updated.client_id, "a-new-client-id")
        self.assertEqual(updated.display_name, "Renamed")
        self.assertIsNone(updated.discovery_fetched_at)

    # ==================================================================
    # S2S endpoint authentication
    # ==================================================================

    async def test_client_registration_requires_a_signature(self):
        """The bootstrap endpoint mints credentials, so an unsigned caller must
        never reach it -- that would hand anyone a client on this instance."""
        resp = await self._d(self.HOME).client.post(
            fed_auth.CLIENT_REGISTRATION_PATH,
            json={"redirect_uris": [f"https://{self.BROKER}/federation/auth/callback"]},
        )
        self.assertEqual(resp.status_code, 401, resp.text)

    async def test_client_registration_rejects_a_non_json_body(self):
        resp = await self._d(self.HOME).client.post(
            fed_auth.CLIENT_REGISTRATION_PATH, content=b"not json"
        )
        self.assertGreaterEqual(resp.status_code, 400, resp.text)

    # ==================================================================
    # Instance chooser
    # ==================================================================

    async def test_login_page_offers_configured_instances(self):
        await self._bootstrap_provider()
        async with get_session(self._d(self.BROKER).engine) as s:
            client_id, _secret = await oidc_flow.register_oidc_client(
                s,
                client_name="an rp",
                redirect_uris=["https://rp.example/cb"],
            )
        resp = await self._d(self.BROKER).client.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://rp.example/cb",
                "scope": "openid",
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("/oauth/authorize/federated", resp.text)
        self.assertIn(self.HOME, resp.text)

    async def test_provider_list_endpoint(self):
        await self._bootstrap_provider()
        resp = await self._d(self.BROKER).client.get("/auth/federated/providers")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["enabled"])
        self.assertEqual([p["domain"] for p in body["providers"]], [self.HOME])

    async def test_provider_list_is_empty_when_disabled(self):
        await self._bootstrap_provider()
        async with get_session(self._d(self.BROKER).engine) as s:
            await fed_auth.set_auth_enabled(s, False)
        resp = await self._d(self.BROKER).client.get("/auth/federated/providers")
        self.assertEqual(resp.json(), {"enabled": False, "providers": []})

    async def test_start_endpoint_returns_an_authorization_url(self):
        await self._bootstrap_provider()
        resp = await self._d(self.BROKER).client.post(
            "/auth/federated/start", json={"address": f"bob@{self.HOME}"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        url = resp.json()["authorization_url"]
        parsed = urlparse(url)
        self.assertEqual(parsed.hostname, self.HOME)
        query = parse_qs(parsed.query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["login_hint"], ["bob"])
        self.assertEqual(
            query["redirect_uri"],
            [f"https://{self.BROKER}{fed_auth.CALLBACK_PATH}"],
        )

    async def test_start_endpoint_refuses_an_unconfigured_instance(self):
        resp = await self._d(self.BROKER).client.post(
            "/auth/federated/start", json={"address": "bob@nowhere.example"}
        )
        self.assertEqual(resp.status_code, 404, resp.text)

    # ==================================================================
    # Native, terminal and browser clients (roadmap T1): a user homed on
    # the peer signs in through the broker and gets a BROKER API session.
    # ==================================================================

    NATIVE_SCOPES = "openid profile offline_access txwtf.api"

    async def _register_native_client(self):
        """A first-party public client like nicotina, registered on the broker."""
        async with get_session(self._d(self.BROKER).engine) as s:
            client_id, _secret = await oidc_flow.register_oidc_client(
                s,
                "nicotina",
                [
                    "http://127.0.0.1/callback",
                    f"https://{self.BROKER}/apps/nicotina/",
                ],
                scopes=self.NATIVE_SCOPES,
                is_confidential=False,
                is_first_party=True,
                allow_device_grant=True,
            )
        return client_id

    async def _sign_in_through_home(self, sign_in_page: str):
        """Take the broker sign-in page's "sign in with your home instance"
        path and return the broker's answer to the callback (its consent
        screen)."""
        broker = self._d(self.BROKER).client
        self.assertIn('action="/oauth/authorize/federated"', sign_in_page)
        chooser = sign_in_page[
            sign_in_page.index('action="/oauth/authorize/federated"') :
        ]
        form = self._hidden(chooser)
        form["csrf_token"] = self._csrf(chooser)
        form["domain"] = self.HOME
        resp = await broker.post(
            "/oauth/authorize/federated", data=form, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302, resp.text)
        self.assertEqual(urlparse(resp.headers["location"]).hostname, self.HOME)
        callback = await self._sign_in_at_home(resp.headers["location"])
        parsed = urlparse(callback)
        return await broker.get(
            parsed.path + "?" + parsed.query, follow_redirects=False
        )

    async def _assert_broker_api_session(self, access_token: str):
        """Exchange the token at the broker and use the session it returns."""
        broker = self._d(self.BROKER).client
        resp = await broker.post(
            "/user/login/oidc", headers={"Authorization": f"Bearer {access_token}"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        login = resp.json()
        self.assertEqual(login["user"]["username"], f"bob@{self.HOME}")
        resp = await broker.get(
            "/user/", headers={"Authorization": f"Bearer {login['token']}"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        me = resp.json()
        self.assertEqual(me["username"], f"bob@{self.HOME}")
        async with get_session(self._d(self.BROKER).engine) as s:
            shadow = (await s.exec(select(User).where(User.id == me["id"]))).one()
        # The shadow account: homed on the peer, no usable local password.
        self.assertEqual(shadow.home_domain, self.HOME)

    async def test_brokered_user_gets_an_api_session_with_code_and_pkce(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        client_id = await self._register_native_client()
        broker = self._d(self.BROKER).client

        # A native app listening on an ephemeral loopback port (RFC 8252).
        redirect_uri = "http://127.0.0.1:49152/callback"
        verifier = secrets.token_urlsafe(48)
        resp = await broker.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": self.NATIVE_SCOPES,
                "state": "native-state",
                "nonce": "native-nonce",
                "code_challenge": oidc_flow.s256_challenge(verifier),
                "code_challenge_method": "S256",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

        consent = await self._sign_in_through_home(resp.text)
        self.assertEqual(consent.status_code, 200, consent.text)
        self.assertIn("Full access to your account", consent.text)
        decision = self._hidden(consent.text)
        decision["csrf_token"] = self._csrf(consent.text)
        decision["decision"] = "approve"
        resp = await broker.post(
            "/oauth/authorize/decision", data=decision, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302, resp.text)
        location = resp.headers["location"]
        self.assertTrue(location.startswith(redirect_uri), location)
        query = parse_qs(urlparse(location).query)
        self.assertEqual(query["state"], ["native-state"])

        resp = await broker.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "client_id": client_id,
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        await self._assert_broker_api_session(resp.json()["access_token"])

    async def test_brokered_user_gets_an_api_session_with_the_device_grant(self):
        await self._mk_user(self.HOME, "bob")
        await self._bootstrap_provider()
        await self._enable_provisioning()
        client_id = await self._register_native_client()
        broker = self._d(self.BROKER).client

        # The terminal app starts the grant and shows the code.
        resp = await broker.post(
            "/oauth/device_authorization",
            data={"client_id": client_id, "scope": self.NATIVE_SCOPES},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        started = resp.json()
        poll = {
            "grant_type": oidc_flow.DEVICE_CODE_GRANT_TYPE,
            "device_code": started["device_code"],
            "client_id": client_id,
        }
        resp = await broker.post("/oauth/token", data=poll)
        self.assertEqual(resp.json()["error"], "authorization_pending")

        # On another device the person opens the verification URI, enters the
        # code, and signs in AT THEIR HOME INSTANCE through the broker.
        path = urlparse(started["verification_uri_complete"])
        page = await broker.get(path.path + "?" + path.query)
        self.assertEqual(page.status_code, 200, page.text)
        resp = await broker.post(
            "/oauth/device",
            data={
                "user_code": started["user_code"],
                "csrf_token": self._csrf(page.text),
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        consent = await self._sign_in_through_home(resp.text)
        self.assertEqual(consent.status_code, 200, consent.text)
        self.assertIn('action="/oauth/device/decision"', consent.text)
        self.assertIn(started["user_code"], consent.text)
        decision = self._hidden(consent.text)
        decision["csrf_token"] = self._csrf(consent.text)
        decision["decision"] = "approve"
        resp = await broker.post("/oauth/device/decision", data=decision)
        self.assertIn("Device connected", resp.text)

        # The device's next poll gets the tokens, and the access token becomes
        # a broker API session for the brokered user.
        resp = await broker.post("/oauth/token", data=poll)
        self.assertEqual(resp.status_code, 200, resp.text)
        tokens = resp.json()
        self.assertIn("refresh_token", tokens)
        await self._assert_broker_api_session(tokens["access_token"])


class FederatedAuthUnitTest(unittest.IsolatedAsyncioTestCase):
    """Pure-function checks that need no application boot."""

    def test_parse_address_forms(self):
        self.assertEqual(
            fed_auth.parse_address("bob@beta.example"), ("bob", "beta.example")
        )
        self.assertEqual(
            fed_auth.parse_address("@bob@Beta.Example"), ("bob", "beta.example")
        )
        self.assertEqual(
            fed_auth.parse_address("acct:bob@beta.example"), ("bob", "beta.example")
        )

    def test_parse_address_rejects_a_bare_name(self):
        with self.assertRaises(FederationError):
            fed_auth.parse_address("bob")

    def test_uri_containment(self):
        self.assertTrue(
            fed_auth._uri_belongs_to("https://beta.example/cb", "beta.example")
        )
        self.assertTrue(
            fed_auth._uri_belongs_to("https://sso.beta.example/cb", "beta.example")
        )
        # A domain that merely ENDS with the peer name is a different domain.
        self.assertFalse(
            fed_auth._uri_belongs_to("https://notbeta.example/cb", "beta.example")
        )
        self.assertFalse(
            fed_auth._uri_belongs_to("https://evil.example/cb", "beta.example")
        )
        self.assertFalse(
            fed_auth._uri_belongs_to("http://beta.example/cb", "beta.example")
        )
        self.assertFalse(
            fed_auth._uri_belongs_to("https://beta.example/cb#frag", "beta.example")
        )

    def test_shadow_username_is_namespaced(self):
        self.assertEqual(
            fed_auth.shadow_username("bob", "beta.example", "sub-1"),
            "bob@beta.example",
        )
        # No username from the upstream: fall back to the subject, still
        # namespaced so it cannot collide with a local account.
        self.assertTrue(
            fed_auth.shadow_username(None, "beta.example", "abcdef").endswith(
                "@beta.example"
            )
        )

    def test_pkce_challenge_is_url_safe_and_unpadded(self):
        challenge = fed_auth._s256("verifier-value")
        self.assertNotIn("=", challenge)
        self.assertNotIn("+", challenge)
        self.assertNotIn("/", challenge)
        self.assertTrue(oidc_flow.verify_pkce_s256("verifier-value", challenge))
