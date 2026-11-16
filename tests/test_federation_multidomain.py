"""
Multi-domain federation integration harness — Federation Phase 12 (item 20).

This spins up **two or three complete tx.wtf app instances in-process**, each
with its own database file, its own signing key, and its own local domain, and
cross-wires their server-to-server surface over real ASGI HTTP. Every peer call
(push to ``/federation/inbox``, live search fan-out, value transfer) travels the
same signed transport a production deployment uses — only the socket is replaced
by an in-process ASGI transport, so the whole federated mesh runs in one test
process without Docker.

It exercises the mandatory Phase 12 scenarios end to end:

  * cross-domain push of posts/replies/reactions/DMs with local notification
    raising, and lazy remote caching (``is_local == False``) on the receiver;
  * **private content never federates** — a targeted (DM/follower) object is
    never returned by a peer's live search;
  * **loop / flood safety** — a fully-meshed triangle never re-delivers or
    loops (each domain stores an object exactly once; relays terminate and the
    redundant edges report ``duplicate``);
  * **trust decay on induced outage** — repeated failed probes drive a peer
    below the trust floor and it drops out of the fan-out;
  * **cross-domain value transfer** with balanced books (sender nostro ==
    -recipient vostro) and **idempotent** re-delivery;
  * **access control & authority** — no domain may mutate another's
    authoritative object (a non-origin ``Delete`` is rejected
    ``FederationAuthorityViolation``), while the true origin's ``Delete`` is
    honored; value transfers are trust-gated.

Run CI-style with the usual file-backed SQLite env (each domain still uses its
own dedicated file, created fresh per test):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedmd.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedmd.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_multidomain.py
"""

import os
import tempfile
import unittest
from decimal import Decimal
from urllib.parse import urlparse

import pytest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import func, select

from txwtf.api import create_app
from txwtf.core import federation as fed
from txwtf.core import fed_search
from txwtf.core import fed_value
from txwtf.core import propagation as prop
from txwtf.core import scrip
from txwtf.core import trust
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import (
    FederatedObject,
    FederatedPeerStatus,
    FederatedTransferStatus,
    FederationPeeringPolicy,
    User,
)

JWT_SECRET = "multidomain-test-secret"

# Per-process scratch directory for the on-disk SQLite files each domain uses.
# Using a unique temp dir (rather than a fixed /tmp/fedmd_*.db path) keeps runs
# from colliding with a stale, possibly root-owned file left by an earlier CI
# container, which previously surfaced as PermissionError on os.remove.
_FEDMD_DIR = tempfile.mkdtemp(prefix="txwtf_fedmd_")


def _fedmd_db_path(name: str) -> str:
    return os.path.join(_FEDMD_DIR, "fedmd_" + name.replace(".", "_") + ".db")


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return {}


class _Domain:
    """One in-process federated domain: app + engine + ASGI client."""

    def __init__(self, name: str):
        self.name = name
        self.db_path = _fedmd_db_path(name)
        self.db_url = "sqlite+aiosqlite:///" + self.db_path
        self.app = None
        self.engine = None
        self._lm = None
        self.client = None

    def base(self) -> str:
        return "http://" + self.name + "/federation"


class _MultiDomainTest(unittest.IsolatedAsyncioTestCase):
    """Base harness that boots a cross-wired federated mesh in-process."""

    # asyncSetUp boots EVERY domain from scratch for EVERY test -- four
    # complete tx.wtf applications per test in the diamond topology, each with
    # its own engine, schema and lifespan. The unit lane runs with
    # --timeout=120, which overrides the project's own 300s default and is not
    # a realistic budget for that on a shared self-hosted runner: these pass in
    # seconds on an idle box and have timed out at exactly 120s in CI while the
    # Playwright lane ran alongside them. This restores the project default for
    # the mesh harness only, so an actual hang is still caught -- just not at a
    # threshold these legitimately cross under load.
    #
    # Inherited by every subclass (_LineTopologyTest, _DiamondTopologyTest,
    # and the concrete cases) through ordinary attribute lookup.
    # 600, not 300: this lane now runs under a coverage tracer measured at
    # 2.4-3.2x on this suite, and these mesh tests boot whole applications, so
    # they moved closest to the cap. test_federation_failover -- which inherits
    # this marker -- blew 300s in CI run 34372313532 for exactly that reason.
    # Recorded as debt rather than a fix: the honest answer is that booting a
    # full app per test is too expensive to sit in the fast lane at all, and a
    # bigger number only buys room.
    pytestmark = pytest.mark.timeout(600)

    DOMAINS = ["alpha.example", "beta.example"]
    MESH_TRUST = Decimal("0.85")

    # -- lifecycle ---------------------------------------------------------

    async def asyncSetUp(self):
        self.domains = {}
        for name in self.DOMAINS:
            self._wipe_db_files(name)
        for name in self.DOMAINS:
            await self._start_domain(name)
        await self._mesh()
        fed_search.reset_state()
        # Relay receivers fetch an origin's key from the origin itself; route
        # those fetches over the in-process mesh too.
        fed.reset_origin_key_cache()
        fed.set_key_fetch_transport(self._key_fetch)

    async def asyncTearDown(self):
        fed.set_key_fetch_transport(None)
        fed.reset_origin_key_cache()
        for d in self.domains.values():
            if d.client is not None:
                await d.client.aclose()
            if d._lm is not None:
                await d._lm.__aexit__(None, None, None)
            if d.engine is not None:
                await d.engine.dispose()
        for name in self.DOMAINS:
            self._wipe_db_files(name)

    @staticmethod
    def _wipe_db_files(name: str):
        path = _fedmd_db_path(name)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except FileNotFoundError:
                pass
            except OSError:
                # A leftover file we can't remove (e.g. owned by another user
                # from a prior container run). Fall back to a fresh unique path
                # so this run isn't blocked by it.
                pass

    async def _start_domain(self, name: str):
        d = _Domain(name)
        d.app = create_app(
            db_url=d.db_url,
            use_null_pool=True,
            jwt_secret=JWT_SECRET,
            disable_background_jobs=True,
        )
        d.engine = get_engine(d.db_url, use_null_pool=True)
        d._lm = LifespanManager(d.app, startup_timeout=60)
        await d._lm.__aenter__()
        d.client = AsyncClient(
            transport=ASGITransport(app=d.app),
            base_url="http://" + name,
        )
        async with get_session(d.engine) as s:
            await fed.set_local_domain(s, name)
            await fed.set_federation_enabled(s, True)
            await fed.get_or_create_signing_key(s)
        self.domains[name] = d

    async def _mesh(self):
        """Cross-register every domain as an active, subscribed peer of the
        others, using each domain's real published signing key."""
        keys = {}
        for name, d in self.domains.items():
            async with get_session(d.engine) as s:
                _, pub = await fed.get_or_create_signing_key(s)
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
                        federation_base_url="http://" + b_name + "/federation",
                        public_key=pub,
                        public_key_id=key_id,
                        do_commit=False,
                    )
                    await prop.upsert_subscription(
                        s, b_name, None, active=True, do_commit=False
                    )
                await s.commit()

    # -- transport routing -------------------------------------------------

    def _route(self, url: str):
        parsed = urlparse(url)
        return self.domains[parsed.hostname].client, parsed.path

    async def _transfer_deliver(self, url, envelope, headers):
        """DeliverFn for send_transfer: resend the *canonical* bytes the sender
        hashed so the detached body signature verifies on the receiver."""
        client, path = self._route(url)
        raw = fed._canonical_bytes(envelope)
        h = dict(headers)
        h["content-type"] = "application/json"
        resp = await client.post(path, content=raw, headers=h)
        return {
            "ok": resp.is_success,
            "status_code": resp.status_code,
            "body": _safe_json(resp),
        }

    async def _key_fetch(self, url):
        """Key fetch for relayed envelopes (fed.resolve_origin_key)."""
        parsed = urlparse(url)
        if parsed.hostname not in self.domains:
            return None
        client, path = self._route(url)
        resp = await client.get(path)
        return resp.json() if resp.is_success else None

    async def _search_fetch(self, url, headers, params):
        """FetchFn for federated_search live fan-out."""
        client, path = self._route(url)
        resp = await client.get(path, headers=headers, params=params)
        resp.raise_for_status()
        return resp.json()

    # -- helpers -----------------------------------------------------------

    async def _make_local(
        self,
        name,
        *,
        obj_type="post",
        activity="Create",
        actor=None,
        audience=None,
        payload=None,
        ref=None,
    ):
        """Author + store a locally-authoritative object on ``name``."""
        d = self.domains[name]
        async with get_session(d.engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
            key_id = fed.build_key_id(name, pub)
            oid = fed.make_object_id(name, obj_type)
            env = fed.build_envelope(
                object_id=oid,
                origin=name,
                activity=activity,
                obj_type=obj_type,
                actor=actor or ("@bob@" + name),
                audience=audience,
                payload=payload if payload is not None else {"content": "hi"},
                ref=ref,
            )
            signed = fed.sign_envelope(env, priv, key_id)
            await prop.store_object(s, signed, is_local=True, do_commit=True)
        return signed

    async def _sign_envelope_as(
        self,
        name,
        *,
        obj_type="post",
        activity="Create",
        actor=None,
        audience=None,
        payload=None,
        ref=None,
    ):
        """Build + sign an envelope from ``name`` without storing it locally."""
        d = self.domains[name]
        async with get_session(d.engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
            key_id = fed.build_key_id(name, pub)
            oid = fed.make_object_id(name, obj_type)
            env = fed.build_envelope(
                object_id=oid,
                origin=name,
                activity=activity,
                obj_type=obj_type,
                actor=actor or ("@bob@" + name),
                audience=audience,
                payload=payload if payload is not None else {"content": "hi"},
                ref=ref,
            )
            return fed.sign_envelope(env, priv, key_id)

    async def _push(self, from_name, to_name, envelope):
        """Deliver a signed envelope to ``to_name``'s inbox over HTTP."""
        client, path = self._route(self.domains[to_name].base() + "/inbox")
        resp = await self.domains[to_name].client.post(
            "/federation/inbox", json=envelope
        )
        return resp

    async def _signed_transfer_post(self, from_name, to_name, envelope):
        """POST a signed Transfer envelope to ``to_name``/federation/transfer,
        authenticated with ``from_name``'s detached request signature."""
        frm = self.domains[from_name]
        async with get_session(frm.engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
        key_id = fed.build_key_id(from_name, pub)
        raw = fed._canonical_bytes(envelope)
        headers = fed.sign_request(
            "POST",
            "/federation/transfer",
            priv,
            key_id,
            body_sha256=fed.body_sha256_hex(raw),
        )
        headers["content-type"] = "application/json"
        return await self.domains[to_name].client.post(
            "/federation/transfer", content=raw, headers=headers
        )

    async def _mk_user(self, name, username):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            with scrip._root_context(s):
                user = User(
                    username=username,
                    password="x",
                    name=username,
                    email=username + "@" + name,
                )
                s.add(user)
                await s.commit()
                await s.refresh(user)
            return user.id

    async def _fund(self, name, uid, amount):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            await scrip.ensure_scrip_currency(s)
            await scrip.mint_scrip(s, uid, Decimal(str(amount)), "seed")

    async def _ensure_scrip(self, name):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            await scrip.ensure_scrip_currency(s)

    async def _count_object(self, name, object_id):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            n = (
                await s.exec(
                    select(func.count())
                    .select_from(FederatedObject)
                    .where(FederatedObject.object_id == object_id)
                )
            ).one()
        return int(n)

    async def _get_object(self, name, object_id):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            return await prop.get_object(s, object_id)

    async def _gossip(self, origin_name, envelope, max_rounds=12):
        """Drive a push + multi-hop relay flood across the whole mesh.

        Breadth-first: each domain that *accepts* an object relays it (advanced
        + re-signed) to its qualifying peers, exactly as production would. The
        driver terminates when no further domain accepts, so an infinite loop
        shows up as a test hang / round-cap trip rather than passing silently.
        """
        log = []
        frontier = [(origin_name, envelope)]
        rounds = 0
        while frontier and rounds < max_rounds:
            rounds += 1
            nxt = []
            for src_name, env in frontier:
                src = self.domains[src_name]
                deliveries = []
                async with get_session(src.engine) as s:
                    targets = await prop.select_relay_targets(s, env, src_name)
                    for peer in targets:
                        advanced = prop.advance_envelope(env, src_name)
                        signed = await prop.resign_for_relay(s, advanced)
                        deliveries.append((peer.domain, signed))
                for peer_domain, signed in deliveries:
                    resp = await self.domains[peer_domain].client.post(
                        "/federation/inbox", json=signed
                    )
                    body = _safe_json(resp)
                    status = body.get("status")
                    log.append(
                        {
                            "src": src_name,
                            "dst": peer_domain,
                            "status": status,
                            "code": resp.status_code,
                        }
                    )
                    if status == "accepted":
                        nxt.append((peer_domain, signed))
            frontier = nxt
        self.assertLess(rounds, max_rounds, "gossip flood did not terminate")
        return log


# ===========================================================================
# Two-domain scenarios
# ===========================================================================


class TestTwoDomainFederation(_MultiDomainTest):
    DOMAINS = ["alpha.example", "beta.example"]

    async def test_cross_domain_push_notifications_and_lazy_cache(self):
        # A local recipient on beta for the targeted activities.
        await self._mk_user("beta.example", "alice")
        recipient = "@alice@beta.example"

        cases = [
            ("post", "Mention", {"content": "hey @alice", "mentions": [recipient]}),
            ("comment", "Reply", {"content": "re: your post", "recipient": recipient}),
            ("reaction", "Reaction", {"recipient": recipient, "emoji": "🔥"}),
            ("dm", "DirectMessage", {"recipient": recipient, "content": "psst"}),
        ]
        for obj_type, activity, payload in cases:
            env = await self._sign_envelope_as(
                "alpha.example",
                obj_type=obj_type,
                activity=activity,
                actor="@bob@alpha.example",
                audience=[recipient],
                payload=payload,
            )
            resp = await self.domains["beta.example"].client.post(
                "/federation/inbox", json=env
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual(body["status"], "accepted")
            # A local notification was raised for alice.
            self.assertTrue(
                body["messaging"].get("notified"),
                "expected a notification for " + activity,
            )
            # beta cached alpha's object as NON-authoritative (lazy cache).
            cached = await self._get_object("beta.example", env["object_id"])
            self.assertIsNotNone(cached)
            self.assertFalse(cached.is_local)
            # alpha never received a copy (single-direction push).
            self.assertEqual(
                await self._count_object("alpha.example", env["object_id"]), 0
            )

    async def test_private_content_never_federates_in_search(self):
        await self._make_local(
            "alpha.example",
            obj_type="post",
            actor="@bob@alpha.example",
            payload={"content": "public zcash announcement"},
        )
        await self._make_local(
            "alpha.example",
            obj_type="dm",
            activity="DirectMessage",
            actor="@bob@alpha.example",
            audience=["@carol@beta.example"],
            payload={"content": "private zcash secret"},
        )

        # beta runs a live federated search; it fans out to alpha's real S2S
        # endpoint. Only the public object comes back, trust-stamped from
        # beta's own view of alpha.
        #
        # Both instances share this process's event loop, so a loaded CI
        # runner can stall alpha's answer past a tight budget (5s once
        # gave peers_responded == 0). The fan-out returns as soon as alpha
        # answers, so a generous budget costs nothing on a healthy run.
        async with get_session(self.domains["beta.example"].engine) as s:
            out = await fed_search.federated_search(
                s, "zcash", fetch=self._search_fetch, timeout=60.0
            )
        self.assertEqual(out["peers_queried"], 1)
        self.assertEqual(out["peers_responded"], 1)
        snippets = " ".join(r.get("snippet") or "" for r in out["remote"])
        self.assertIn("public", snippets)
        self.assertNotIn("secret", snippets)
        for r in out["remote"]:
            self.assertEqual(r["instance"], "alpha.example")
            self.assertAlmostEqual(r["trust"], float(self.MESH_TRUST), places=2)

    async def test_cross_domain_value_transfer_balanced_and_idempotent(self):
        await self._ensure_scrip("alpha.example")
        await self._ensure_scrip("beta.example")
        carol = await self._mk_user("alpha.example", "carol")
        await self._fund("alpha.example", carol, "500")
        await self._mk_user("beta.example", "dave")

        # --- send_transfer: escrow on alpha, credit on beta, over real HTTP.
        async with get_session(self.domains["alpha.example"].engine) as s:
            record = await fed_value.send_transfer(
                s,
                from_user_id=carol,
                from_actor="@carol@alpha.example",
                to_actor="@dave@beta.example",
                amount=Decimal("100"),
                currency="SCRIP",
                deliver=self._transfer_deliver,
            )
            self.assertEqual(record.status, FederatedTransferStatus.SETTLED)

        # carol debited 100; alpha nostro reserve holds +100.
        async with get_session(self.domains["alpha.example"].engine) as s:
            with scrip._root_context(s):
                bank = scrip.Bank(s)
                carol_bal = await bank.balance(await bank.account("carol"), "SCRIP")
            alpha_nostro = await fed_value.get_reserve_balance(
                s, "beta.example", "SCRIP"
            )
        self.assertEqual(carol_bal, Decimal("400"))
        self.assertEqual(alpha_nostro, Decimal("100"))

        # dave credited 100; beta vostro reserve is -100 (balanced books).
        async with get_session(self.domains["beta.example"].engine) as s:
            with scrip._root_context(s):
                bank = scrip.Bank(s)
                dave_bal = await bank.balance(await bank.account("dave"), "SCRIP")
            beta_vostro = await fed_value.get_reserve_balance(
                s, "alpha.example", "SCRIP"
            )
        self.assertEqual(dave_bal, Decimal("100"))
        self.assertEqual(beta_vostro, Decimal("-100"))
        # nostro + vostro == 0 → the two-domain books balance.
        self.assertEqual(alpha_nostro + beta_vostro, Decimal("0"))

        # --- idempotency: re-deliver the SAME transfer envelope twice at the
        # HTTP layer; dave is credited only once.
        env = await self._sign_envelope_as(
            "alpha.example",
            obj_type=fed_value.TRANSFER_OBJ_TYPE,
            activity=fed_value.TRANSFER_ACTIVITY,
            actor="@carol@alpha.example",
            audience=["@dave@beta.example"],
            payload={
                "sender": "@carol@alpha.example",
                "recipient": "@dave@beta.example",
                "currency": "SCRIP",
                "amount": "25",
                "memo": "dup",
            },
        )
        r1 = await self._signed_transfer_post("alpha.example", "beta.example", env)
        r2 = await self._signed_transfer_post("alpha.example", "beta.example", env)
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r1.json()["receipt_id"], r2.json()["receipt_id"])
        async with get_session(self.domains["beta.example"].engine) as s:
            with scrip._root_context(s):
                bank = scrip.Bank(s)
                dave_bal = await bank.balance(await bank.account("dave"), "SCRIP")
        # 100 (first transfer) + 25 (dup transfer credited once) == 125.
        self.assertEqual(dave_bal, Decimal("125"))

    async def test_transfer_is_trust_gated(self):
        await self._ensure_scrip("alpha.example")
        carol = await self._mk_user("alpha.example", "carol")
        await self._fund("alpha.example", carol, "500")
        # Demote alpha's trust in beta below the acceptance floor.
        async with get_session(self.domains["alpha.example"].engine) as s:
            peer = await fed.get_peer(s, "beta.example")
            peer.effective_trust = Decimal("0.05")
            s.add(peer)
            await s.commit()

        async with get_session(self.domains["alpha.example"].engine) as s:
            with self.assertRaises(Exception) as ctx:
                await fed_value.send_transfer(
                    s,
                    from_user_id=carol,
                    from_actor="@carol@alpha.example",
                    to_actor="@dave@beta.example",
                    amount=Decimal("10"),
                    currency="SCRIP",
                    deliver=self._transfer_deliver,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationUntrustedPeer)

    async def test_trust_decays_on_induced_outage(self):
        # Repeated failed availability probes decay beta's effective trust
        # until it falls below the floor and drops out of the search fan-out.
        await self._make_local(
            "beta.example",
            obj_type="post",
            payload={"content": "beta ripple content"},
        )
        # Confirm beta is initially reachable in alpha's fan-out.
        async with get_session(self.domains["alpha.example"].engine) as s:
            out = await fed_search.federated_search(
                s, "ripple", fetch=self._search_fetch, timeout=5.0
            )
        self.assertEqual(out["peers_queried"], 1)

        trusts = []
        async with get_session(self.domains["alpha.example"].engine) as s:
            peer = await fed.get_peer(s, "beta.example")
            for _ in range(40):
                t = await trust.record_probe(s, peer, ok=False)
                trusts.append(t)
        # Trust decayed monotonically and dropped below the gate.
        self.assertLess(trusts[-1], trusts[0])
        self.assertFalse(trust.passes_trust_gate(trusts[-1]))

        # The now-untrusted peer is excluded from the fan-out.
        async with get_session(self.domains["alpha.example"].engine) as s:
            out = await fed_search.federated_search(
                s, "ripple", fetch=self._search_fetch, timeout=5.0
            )
        self.assertEqual(out["peers_queried"], 0)


# ===========================================================================
# Three-domain scenarios (fully meshed triangle)
# ===========================================================================


class TestTriangleFederation(_MultiDomainTest):
    DOMAINS = ["alpha.example", "beta.example", "gamma.example"]

    async def test_triangle_flood_has_no_loops_or_duplicates(self):
        env = await self._make_local(
            "alpha.example",
            obj_type="post",
            payload={"content": "meshed triangle broadcast"},
        )
        log = await self._gossip("alpha.example", env)

        # alpha is authoritative; beta and gamma each cached exactly one copy.
        alpha_obj = await self._get_object("alpha.example", env["object_id"])
        self.assertTrue(alpha_obj.is_local)
        for name in ("beta.example", "gamma.example"):
            self.assertEqual(await self._count_object(name, env["object_id"]), 1)
            obj = await self._get_object(name, env["object_id"])
            self.assertFalse(obj.is_local)

        # Each of the two receivers accepted exactly once; the redundant mesh
        # edges reported "duplicate" (flood control), and nothing looped.
        accepted = [d for d in log if d["status"] == "accepted"]
        duplicates = [d for d in log if d["status"] == "duplicate"]
        self.assertEqual(len(accepted), 2, log)
        self.assertGreaterEqual(len(duplicates), 1, log)
        self.assertFalse(any(d["status"] == "loop" for d in log), log)
        # alpha (the origin) is never re-delivered its own object.
        self.assertFalse(any(d["dst"] == "alpha.example" for d in log), log)

    async def test_non_origin_cannot_mutate_foreign_object(self):
        # alpha authors an object and pushes it to beta and gamma.
        env = await self._make_local(
            "alpha.example",
            obj_type="post",
            payload={"content": "alpha authoritative post"},
        )
        for name in ("beta.example", "gamma.example"):
            resp = await self.domains[name].client.post("/federation/inbox", json=env)
            self.assertEqual(resp.status_code, 200, resp.text)

        # gamma (NOT the origin) tries to Delete alpha's object on beta.
        forged = await self._sign_envelope_as(
            "gamma.example",
            obj_type="post",
            activity="Delete",
            actor="@mallory@gamma.example",
            ref=env["object_id"],
            payload={"content": "forged delete"},
        )
        resp = await self.domains["beta.example"].client.post(
            "/federation/inbox", json=forged
        )
        self.assertEqual(resp.status_code, 403, resp.text)
        # beta still holds alpha's object, un-tombstoned.
        obj = await self._get_object("beta.example", env["object_id"])
        self.assertFalse(obj.is_deleted)

        # The true origin (alpha) CAN delete it — authority is honored.
        legit = await self._sign_envelope_as(
            "alpha.example",
            obj_type="post",
            activity="Delete",
            actor="@bob@alpha.example",
            ref=env["object_id"],
            payload={"content": "origin delete"},
        )
        resp = await self.domains["beta.example"].client.post(
            "/federation/inbox", json=legit
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        obj = await self._get_object("beta.example", env["object_id"])
        self.assertTrue(obj.is_deleted)


if __name__ == "__main__":
    unittest.main()
