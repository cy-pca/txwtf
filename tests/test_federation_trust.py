"""
Tests for the federation web of trust — Phase 8.

Covers:
  * behavior collectors (probes / abuse / rate-violation / signature failure)
    in ``txwtf.core.trust`` and their effect on ``effective_trust``,
  * advisory peer-of-peer trust edges (CRUD) and transitive trust resolution,
  * the ``/admin/federation`` administration API.

Run CI-style with file-backed SQLite (the harness disposes engines, which
breaks bare in-memory SQLite):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedtrust.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedtrust.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_trust.py
"""

from decimal import Decimal
from unittest import mock

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from txwtf.core import trust
from txwtf.core import federation as fed
from txwtf.core.db import get_session
from txwtf.core.model import FederatedPeerStatus, User

# Reuse the federation DB test harness + signed-peer helper.
from tests.test_federation_propagation import (
    PeerIdentity,
    _FederationDBTest,
    get_client,
)
from tests.conftest import make_user_admin

# ===========================================================================
# Behavior collectors
# ===========================================================================


class TestBehaviorCollectors(_FederationDBTest):
    async def _peer(self, base_trust=Decimal("0.8")):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=base_trust)
        return peer

    async def test_probe_success_sets_latency_and_seen(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, "peer.example")
            eff = await trust.record_probe(session, p, ok=True, latency_ms=120)
            self.assertIsNotNone(p.last_seen_at)
            self.assertEqual(int(p.avg_latency_ms), 120)
            # Full uptime + fast latency keeps effective near base.
            self.assertGreater(eff, Decimal("0.5"))

    async def test_probe_failures_decay_uptime_and_trust(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, "peer.example")
            before = Decimal(str(p.effective_trust))
            await trust.record_probe(session, p, ok=False)
            await trust.record_probe(session, p, ok=False)
            after = await trust.record_probe(session, p, ok=False)
            self.assertLess(Decimal(str(p.uptime_ratio)), Decimal("1"))
            self.assertLess(after, before)

    async def test_latency_ewma_blends_samples(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, "peer.example")
            await trust.record_probe(session, p, ok=True, latency_ms=100)
            self.assertEqual(int(p.avg_latency_ms), 100)
            await trust.record_probe(session, p, ok=True, latency_ms=300)
            # alpha=0.3 -> 0.3*300 + 0.7*100 = 160
            self.assertEqual(int(p.avg_latency_ms), 160)

    async def test_abuse_report_lowers_trust(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, "peer.example")
            before = Decimal(str(p.effective_trust))
            after = await trust.record_abuse_report(session, p)
            self.assertEqual(int(p.abuse_reports), 1)
            self.assertLess(after, before)

    async def test_rate_violation_stamps_time_and_lowers_trust(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, "peer.example")
            before = Decimal(str(p.effective_trust))
            after = await trust.record_rate_violation(session, p)
            self.assertEqual(int(p.rate_violations), 1)
            self.assertIsNotNone(p.last_rate_violation_at)
            self.assertLess(after, before)

    async def test_signature_failure_collector(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, "peer.example")
            before = Decimal(str(p.effective_trust))
            after = await trust.record_signature_failure(session, p)
            self.assertEqual(int(p.signature_failures), 1)
            self.assertLess(after, before)


# ===========================================================================
# Trust-edge CRUD
# ===========================================================================


class TestTrustEdges(_FederationDBTest):
    async def test_upsert_and_get(self):
        async with get_session(self._db_engine) as session:
            edge = await trust.upsert_trust_edge(
                session, "A.Example", "B.Example", Decimal("0.7")
            )
            self.assertEqual(edge.from_domain, "a.example")
            self.assertEqual(edge.to_domain, "b.example")
            self.assertEqual(Decimal(str(edge.asserted_trust)), Decimal("0.7"))
            again = await trust.get_trust_edge(session, "a.example", "b.example")
            self.assertIsNotNone(again)

    async def test_upsert_updates_existing(self):
        async with get_session(self._db_engine) as session:
            await trust.upsert_trust_edge(
                session, "a.example", "b.example", Decimal("0.2")
            )
            await trust.upsert_trust_edge(
                session, "a.example", "b.example", Decimal("0.9")
            )
            edges = await trust.list_trust_edges(session, from_domain="a.example")
            self.assertEqual(len(edges), 1)
            self.assertEqual(Decimal(str(edges[0].asserted_trust)), Decimal("0.9"))

    async def test_clamps_out_of_range(self):
        async with get_session(self._db_engine) as session:
            edge = await trust.upsert_trust_edge(
                session, "a.example", "b.example", Decimal("5")
            )
            self.assertEqual(Decimal(str(edge.asserted_trust)), Decimal("1"))

    async def test_list_filters(self):
        async with get_session(self._db_engine) as session:
            await trust.upsert_trust_edge(
                session, "a.example", "c.example", Decimal("0.5")
            )
            await trust.upsert_trust_edge(
                session, "b.example", "c.example", Decimal("0.4")
            )
            to_c = await trust.list_trust_edges(session, to_domain="c.example")
            self.assertEqual(len(to_c), 2)
            from_a = await trust.list_trust_edges(session, from_domain="a.example")
            self.assertEqual(len(from_a), 1)


# ===========================================================================
# Transitive trust resolution
# ===========================================================================


class TestTransitiveResolution(_FederationDBTest):
    async def test_direct_active_peer_returns_effective(self):
        peer = PeerIdentity("a.example")
        await self._register_peer(peer, base_trust=Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            resolved = await trust.resolve_trust(session, "a.example")
            p = await fed.get_peer(session, "a.example")
            self.assertEqual(resolved, Decimal(str(p.effective_trust)))

    async def test_unknown_with_no_evidence_is_zero(self):
        async with get_session(self._db_engine) as session:
            self.assertEqual(
                await trust.resolve_trust(session, "nobody.example"), Decimal("0")
            )

    async def test_transitive_via_direct_peer(self):
        a = PeerIdentity("a.example")
        await self._register_peer(a, base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            await trust.upsert_trust_edge(
                session, "a.example", "c.example", Decimal("0.8")
            )
            direct = await fed.get_peer(session, "a.example")
            expected = trust.compute_transitive_trust(
                Decimal(str(direct.effective_trust)),
                Decimal("0.8"),
                distance=2,
            )
            resolved = await trust.resolve_trust(session, "c.example")
            self.assertGreater(resolved, Decimal("0"))
            self.assertEqual(resolved, expected)
            # Conservative: never exceeds the indirect-trust ceiling.
            self.assertLessEqual(resolved, trust.indirect_trust_ceiling())

    async def test_edge_from_inactive_peer_ignored(self):
        a = PeerIdentity("a.example")
        await self._register_peer(
            a, base_trust=Decimal("0.9"), status=FederatedPeerStatus.PENDING
        )
        async with get_session(self._db_engine) as session:
            await trust.upsert_trust_edge(
                session, "a.example", "c.example", Decimal("0.8")
            )
            # The only edge originates from a non-active peer -> no evidence.
            self.assertEqual(
                await trust.resolve_trust(session, "c.example"), Decimal("0")
            )

    async def test_trust_breakdown_shape(self):
        a = PeerIdentity("a.example")
        await self._register_peer(a, base_trust=Decimal("0.7"))
        async with get_session(self._db_engine) as session:
            await trust.upsert_trust_edge(
                session, "a.example", "c.example", Decimal("0.6")
            )
            direct = await trust.trust_breakdown(session, "a.example")
            self.assertTrue(direct["known"])
            self.assertIn("behavior", direct)
            self.assertIn("effective_trust", direct)
            indirect = await trust.trust_breakdown(session, "c.example")
            self.assertFalse(indirect["known"])
            self.assertEqual(len(indirect["transitive_paths"]), 1)
            self.assertEqual(indirect["transitive_paths"][0]["via"], "a.example")


# ===========================================================================
# Admin API
# ===========================================================================


class TestAdminFederationAPI(_FederationDBTest):
    async def _admin_token(self, manager_app) -> str:
        from txwtf.core import gen_user

        fakeuser = gen_user()
        async with get_client(manager_app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            self.assertEqual(login.status_code, 200, login.text)
            token = login.json()["token"]
        # Grant federation-admin via the admin group.
        async with get_session(self._db_engine) as session:
            row = (
                await session.exec(
                    select(User).where(User.username == fakeuser.username)
                )
            ).first()
            await make_user_admin(session, row.id)
        return token

    async def test_requires_auth(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/admin/federation/peers")
                self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_settings_get_and_update(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                resp = await ac.get("/admin/federation/settings")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["local_domain"], self.LOCAL_DOMAIN)

                upd = await ac.put(
                    "/admin/federation/settings",
                    json={"peering_policy": "allowlist", "enabled": True},
                )
                self.assertEqual(upd.status_code, 200, upd.text)
                self.assertEqual(upd.json()["peering_policy"], "allowlist")

    async def test_peer_lifecycle(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                created = await ac.post(
                    "/admin/federation/peers",
                    json={
                        "domain": "Peer.Example",
                        "base_trust": "0.6",
                        "status": "active",
                        "federation_base_url": "https://peer.example/federation",
                    },
                )
                self.assertEqual(created.status_code, 201, created.text)
                self.assertEqual(created.json()["domain"], "peer.example")

                listed = await ac.get("/admin/federation/peers")
                self.assertEqual(listed.status_code, 200, listed.text)
                self.assertEqual(listed.json()["total"], 1)

                detail = await ac.get("/admin/federation/peers/peer.example")
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertIn("trust", detail.json())

                patched = await ac.patch(
                    "/admin/federation/peers/peer.example",
                    json={"status": "suspended", "base_trust": "0.9"},
                )
                self.assertEqual(patched.status_code, 200, patched.text)
                self.assertEqual(patched.json()["status"], "suspended")
                self.assertEqual(patched.json()["base_trust"], "0.9000")

                deleted = await ac.delete("/admin/federation/peers/peer.example")
                self.assertEqual(deleted.status_code, 204, deleted.text)
                gone = await ac.get("/admin/federation/peers/peer.example")
                self.assertEqual(gone.status_code, 404, gone.text)

    async def test_duplicate_peer_conflict(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                body = {"domain": "dup.example"}
                first = await ac.post("/admin/federation/peers", json=body)
                self.assertEqual(first.status_code, 201, first.text)
                second = await ac.post("/admin/federation/peers", json=body)
                self.assertEqual(second.status_code, 409, second.text)

    async def test_abuse_report_endpoint_lowers_trust(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                await ac.post(
                    "/admin/federation/peers",
                    json={
                        "domain": "bad.example",
                        "status": "active",
                        "base_trust": "0.8",
                    },
                )
                before = (await ac.get("/admin/federation/peers/bad.example")).json()[
                    "peer"
                ]["effective_trust"]
                rep = await ac.post(
                    "/admin/federation/peers/bad.example/abuse",
                    json={"count": 2},
                )
                self.assertEqual(rep.status_code, 200, rep.text)
                self.assertLess(
                    Decimal(rep.json()["effective_trust"]),
                    Decimal(before),
                )
                self.assertEqual(int(rep.json()["behavior"]["abuse_reports"]), 2)

    async def test_trust_edges_and_resolution(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                await ac.post(
                    "/admin/federation/peers",
                    json={
                        "domain": "a.example",
                        "status": "active",
                        "base_trust": "0.9",
                    },
                )
                edge = await ac.put(
                    "/admin/federation/trust/edges",
                    json={
                        "from_domain": "a.example",
                        "to_domain": "c.example",
                        "asserted_trust": "0.8",
                    },
                )
                self.assertEqual(edge.status_code, 200, edge.text)
                edges = await ac.get(
                    "/admin/federation/trust/edges?to_domain=c.example"
                )
                self.assertEqual(edges.json()["total"], 1)
                resolved = await ac.get("/admin/federation/trust/c.example")
                self.assertEqual(resolved.status_code, 200, resolved.text)
                self.assertFalse(resolved.json()["known"])
                self.assertEqual(len(resolved.json()["transitive_paths"]), 1)

    async def test_probe_fetches_descriptor_at_peer_origin(self):
        # federation_base_url is ".../federation"; the descriptor is rooted at
        # the peer's origin. Anything else 404s, which would record downtime.
        requested = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            if str(request.url) == "https://peer.example/.well-known/txwtf":
                return httpx.Response(200, json={"domain": "peer.example"})
            return httpx.Response(404)

        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            return real_client(*args, **kwargs)

        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                created = await ac.post(
                    "/admin/federation/peers",
                    json={
                        "domain": "peer.example",
                        "status": "active",
                        "base_trust": "0.8",
                        "federation_base_url": "https://peer.example/federation",
                    },
                )
                self.assertEqual(created.status_code, 201, created.text)
                before = (await ac.get("/admin/federation/peers/peer.example")).json()[
                    "peer"
                ]["effective_trust"]
                with mock.patch(
                    "txwtf.api.admin_federation.httpx.AsyncClient", fake_client
                ):
                    probe = await ac.post("/admin/federation/peers/peer.example/probe")
                self.assertEqual(probe.status_code, 200, probe.text)
                self.assertEqual(requested, ["https://peer.example/.well-known/txwtf"])
                self.assertTrue(probe.json()["ok"], probe.json())
                self.assertGreaterEqual(
                    Decimal(probe.json()["effective_trust"]), Decimal(before)
                )

    async def test_dashboard(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                await ac.post(
                    "/admin/federation/peers",
                    json={
                        "domain": "a.example",
                        "status": "active",
                        "base_trust": "0.9",
                    },
                )
                await ac.post(
                    "/admin/federation/peers",
                    json={
                        "domain": "b.example",
                        "status": "pending",
                        "base_trust": "0.1",
                    },
                )
                dash = await ac.get("/admin/federation/dashboard")
                self.assertEqual(dash.status_code, 200, dash.text)
                data = dash.json()
                self.assertEqual(data["total_peers"], 2)
                self.assertIn("active", data["by_status"])
                self.assertGreaterEqual(data["trusted_peers"], 1)
