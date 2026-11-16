"""
Unit tests for the BGP-inspired path-vector routing layer
(``txwtf.core.fed_routing``).

These are fast, DB-backed but HTTP-free tests that exercise the routing
information base (RIB), the best-path decision process, advertisement import
(including loop and split-horizon handling), multi-homed failover ordering, and
the admin network-graph projection.

Run with::

    TXWTF_TEST_MODE=1 TXWTF_API_DB_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_API_DATABASE_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_DISABLE_BG_JOBS=1 pytest tests/test_federation_routing.py
"""

import os
import unittest
from decimal import Decimal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from txwtf.core.db import get_engine, get_session
from txwtf.core import federation as fed
from txwtf.core import fed_routing
from txwtf.core.model import FederatedPeerStatus, FederationPeeringPolicy
from tests.utils import reset_test_database


def _peer_kwargs(domain: str):
    priv = Ed25519PrivateKey.generate()
    pem = fed._public_pem(priv)
    return {
        "federation_base_url": f"https://{domain}/federation",
        "public_key": pem,
        "public_key_id": fed.build_key_id(domain, pem),
    }


class _RoutingDBTest(unittest.IsolatedAsyncioTestCase):
    LOCAL_DOMAIN = "local.example"

    def _engine(self):
        db_url = (
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://"
        )
        use_null_pool = os.environ.get("TXWTF_TEST_MODE", "0") == "1"
        return get_engine(db_url, use_null_pool=use_null_pool)

    async def asyncSetUp(self):
        await reset_test_database()
        self._db_engine = self._engine()
        async with get_session(self._db_engine) as session:
            await fed.set_local_domain(session, self.LOCAL_DOMAIN)
            await fed.set_federation_enabled(session, True)

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    async def _peer(
        self,
        domain: str,
        *,
        base_trust=Decimal("0.8"),
        status=FederatedPeerStatus.ACTIVE,
        peering_policy=FederationPeeringPolicy.PUSH_PULL,
        avg_latency_ms=10,
    ):
        async with get_session(self._db_engine) as session:
            peer = await fed.add_peer(
                session,
                domain,
                base_trust=base_trust,
                status=status,
                peering_policy=peering_policy,
                **_peer_kwargs(domain),
            )
            peer.avg_latency_ms = avg_latency_ms
            session.add(peer)
            await session.commit()


class TestDecisionKey(unittest.TestCase):
    def test_local_pref_dominates_path_length(self):
        high_pref_long = fed_routing._decision_key(
            local_pref=Decimal("0.9"), path_length=5, latency_ms=1, next_hop="a"
        )
        low_pref_short = fed_routing._decision_key(
            local_pref=Decimal("0.5"), path_length=1, latency_ms=1, next_hop="b"
        )
        self.assertLess(high_pref_long, low_pref_short)

    def test_shorter_path_wins_at_equal_pref(self):
        short = fed_routing._decision_key(
            local_pref=Decimal("0.8"), path_length=1, latency_ms=50, next_hop="z"
        )
        long = fed_routing._decision_key(
            local_pref=Decimal("0.8"), path_length=3, latency_ms=1, next_hop="a"
        )
        self.assertLess(short, long)

    def test_latency_breaks_equal_pref_and_length(self):
        fast = fed_routing._decision_key(
            local_pref=Decimal("0.8"), path_length=2, latency_ms=5, next_hop="z"
        )
        slow = fed_routing._decision_key(
            local_pref=Decimal("0.8"), path_length=2, latency_ms=99, next_hop="a"
        )
        self.assertLess(fast, slow)

    def test_next_hop_is_deterministic_tiebreak(self):
        a = fed_routing._decision_key(
            local_pref=Decimal("0.8"), path_length=2, latency_ms=5, next_hop="a"
        )
        b = fed_routing._decision_key(
            local_pref=Decimal("0.8"), path_length=2, latency_ms=5, next_hop="b"
        )
        self.assertLess(a, b)


class TestAdvertisementImport(_RoutingDBTest):
    async def test_import_learns_route_and_selects_best(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            # b advertises reachability to c via [b, c].
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["b.example", "c.example"],
            )
            self.assertIsNotNone(route)
            self.assertEqual(route.next_hop, "b.example")
            self.assertEqual(route.path_length, 2)
            best = await fed_routing.best_route(session, "c.example")
            self.assertIsNotNone(best)
            self.assertEqual(best.next_hop, "b.example")

    async def test_loop_advertisement_rejected(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            # Path already contains our local domain → loop, reject.
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["b.example", self.LOCAL_DOMAIN, "c.example"],
            )
            self.assertIsNone(route)

    async def test_route_to_self_rejected(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain=self.LOCAL_DOMAIN,
                as_path=["b.example", self.LOCAL_DOMAIN],
            )
            self.assertIsNone(route)

    async def test_neighbor_must_be_first_hop(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["x.example", "c.example"],  # b is not first
            )
            self.assertIsNone(route)

    async def test_overlong_path_rejected(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            long_path = ["b.example"] + [
                f"h{i}.example" for i in range(fed_routing.MAX_AS_PATH)
            ]
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain=long_path[-1],
                as_path=long_path,
            )
            self.assertIsNone(route)


class TestMultiHomingAndFailover(_RoutingDBTest):
    async def test_two_routes_kept_and_ranked(self):
        # Two neighbors both reach d.example; higher-trust neighbor wins.
        await self._peer("b.example", base_trust=Decimal("0.9"))
        await self._peer("e.example", base_trust=Decimal("0.6"))
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="d.example",
                as_path=["b.example", "d.example"],
            )
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="e.example",
                dest_domain="d.example",
                as_path=["e.example", "d.example"],
            )
            routes = await fed_routing.list_routes(session, dest_domain="d.example")
            self.assertEqual(len(routes), 2)
            ranked = await fed_routing.ranked_next_hops(session, "d.example")
            self.assertEqual([p.domain for p in ranked][0], "b.example")
            self.assertIn("e.example", [p.domain for p in ranked])

    async def test_withdraw_via_reconverges(self):
        await self._peer("b.example", base_trust=Decimal("0.9"))
        await self._peer("e.example", base_trust=Decimal("0.6"))
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="d.example",
                as_path=["b.example", "d.example"],
            )
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="e.example",
                dest_domain="d.example",
                as_path=["e.example", "d.example"],
            )
            # b goes down → withdraw its routes; e becomes best.
            await fed_routing.withdraw_via(session, "b.example")
            best = await fed_routing.best_route(session, "d.example")
            self.assertIsNotNone(best)
            self.assertEqual(best.next_hop, "e.example")
            ranked = await fed_routing.ranked_next_hops(session, "d.example")
            self.assertEqual([p.domain for p in ranked], ["e.example"])

    async def test_ranked_excludes_path_domains(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["b.example", "c.example"],
            )
            # Exclude b (already on the envelope path) → no usable next hop.
            ranked = await fed_routing.ranked_next_hops(
                session, "c.example", exclude=["b.example"]
            )
            self.assertEqual(ranked, [])

    async def test_direct_peer_is_implicit_route(self):
        await self._peer("c.example")
        async with get_session(self._db_engine) as session:
            ranked = await fed_routing.ranked_next_hops(session, "c.example")
            self.assertEqual([p.domain for p in ranked], ["c.example"])

    async def test_withdraw_dest_bans_destination(self):
        # d.example is reachable via two neighbors; banning the destination
        # withdraws every route to it regardless of next hop.
        await self._peer("b.example", base_trust=Decimal("0.9"))
        await self._peer("e.example", base_trust=Decimal("0.6"))
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="d.example",
                as_path=["b.example", "d.example"],
            )
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="e.example",
                dest_domain="d.example",
                as_path=["e.example", "d.example"],
            )
            n = await fed_routing.withdraw_dest(session, "d.example")
            self.assertEqual(n, 2)
            self.assertIsNone(await fed_routing.best_route(session, "d.example"))
            self.assertEqual(
                await fed_routing.ranked_next_hops(session, "d.example"), []
            )
            # No active routes remain to the banned destination.
            active = await fed_routing.list_routes(session, dest_domain="d.example")
            self.assertEqual(active, [])


class TestAdvertisementBuild(_RoutingDBTest):
    async def test_build_includes_self_and_best_routes(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["b.example", "c.example"],
            )
            ads = await fed_routing.build_advertisements(
                session, to_peer_domain="z.example"
            )
            dests = {a["dest"]: a for a in ads}
            self.assertIn(self.LOCAL_DOMAIN, dests)
            self.assertEqual(dests[self.LOCAL_DOMAIN]["as_path"], [self.LOCAL_DOMAIN])
            self.assertIn("c.example", dests)
            # Our domain is prepended to the advertised path.
            self.assertEqual(
                dests["c.example"]["as_path"],
                [self.LOCAL_DOMAIN, "b.example", "c.example"],
            )

    async def test_poison_reverse_not_advertised_back(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["b.example", "c.example"],
            )
            # Do not advertise the c-route back toward b (b is on its path).
            ads = await fed_routing.build_advertisements(
                session, to_peer_domain="b.example"
            )
            dests = {a["dest"] for a in ads}
            self.assertNotIn("c.example", dests)
            # But we still advertise ourselves and not b's own domain.
            self.assertIn(self.LOCAL_DOMAIN, dests)
            self.assertNotIn("b.example", dests)


class TestNetworkGraph(_RoutingDBTest):
    async def test_graph_has_self_peers_and_remote_nodes(self):
        await self._peer("b.example")
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain="b.example",
                dest_domain="c.example",
                as_path=["b.example", "c.example"],
            )
            graph = await fed_routing.network_graph(session)
            self.assertEqual(graph["local_domain"], self.LOCAL_DOMAIN)
            node_domains = {n["domain"]: n for n in graph["nodes"]}
            self.assertEqual(node_domains[self.LOCAL_DOMAIN]["kind"], "self")
            self.assertEqual(node_domains["b.example"]["kind"], "peer")
            self.assertIn("c.example", node_domains)
            self.assertTrue(node_domains["c.example"]["reachable"])
            # A direct peer edge and a route edge both exist.
            kinds = {(e["source"], e["target"], e["kind"]) for e in graph["edges"]}
            self.assertIn((self.LOCAL_DOMAIN, "b.example", "peer"), kinds)
            self.assertIn((self.LOCAL_DOMAIN, "b.example", "route"), kinds)
            self.assertIn(("b.example", "c.example", "route"), kinds)


class TestNetworkHealth(_RoutingDBTest):
    async def _learn(self, from_domain, dest, path):
        async with get_session(self._db_engine) as session:
            await fed_routing.import_advertisement(
                session,
                from_peer_domain=from_domain,
                dest_domain=dest,
                as_path=path,
            )

    async def test_health_counts_peers_routes_and_destinations(self):
        # Two direct peers, both reaching d.example (multi-homed), plus a
        # single-homed z.example reachable only via b.example.
        await self._peer("b.example", base_trust=Decimal("0.9"))
        await self._peer("e.example", base_trust=Decimal("0.6"))
        await self._learn("b.example", "d.example", ["b.example", "d.example"])
        await self._learn("e.example", "d.example", ["e.example", "d.example"])
        await self._learn("b.example", "z.example", ["b.example", "z.example"])
        async with get_session(self._db_engine) as session:
            health = await fed_routing.network_health(session)
        self.assertEqual(health["local_domain"], self.LOCAL_DOMAIN)
        self.assertEqual(health["peers"]["total"], 2)
        self.assertEqual(health["peers"]["eligible"], 2)
        # d, z learned as routes; b, e are direct peers → 4 known destinations.
        self.assertEqual(health["destinations"]["known"], 4)
        self.assertEqual(health["destinations"]["reachable"], 4)
        self.assertEqual(health["destinations"]["unreachable"], 0)
        # d.example is multi-homed (via b and e); b, e, z are single-homed.
        self.assertEqual(health["destinations"]["multi_homed"], 1)
        self.assertEqual(health["destinations"]["single_homed"], 3)
        self.assertIn("z.example", health["destinations"]["single_homed_domains"])
        self.assertNotIn("d.example", health["destinations"]["single_homed_domains"])
        self.assertGreater(health["routes"]["total"], 0)
        self.assertGreaterEqual(health["routes"]["best"], 1)

    async def test_health_reflects_node_going_down(self):
        await self._peer("b.example", base_trust=Decimal("0.9"))
        await self._peer("e.example", base_trust=Decimal("0.6"))
        await self._learn("b.example", "d.example", ["b.example", "d.example"])
        await self._learn("e.example", "d.example", ["e.example", "d.example"])
        async with get_session(self._db_engine) as session:
            before = await fed_routing.network_health(session)
            self.assertEqual(before["destinations"]["multi_homed"], 1)
            # b.example goes down → withdraw its routes; d falls back to e only.
            await fed_routing.withdraw_via(session, "b.example")
        async with get_session(self._db_engine) as session:
            after = await fed_routing.network_health(session)
        # d.example is now single-homed (only e), still reachable.
        self.assertEqual(after["destinations"]["multi_homed"], 0)
        self.assertIn("d.example", after["destinations"]["single_homed_domains"])
        self.assertGreaterEqual(after["routes"]["withdrawn"], 1)
        # Resilience dropped now that failover is no longer possible for d.
        self.assertLess(
            after["resilience"]["multi_homed_ratio"],
            before["resilience"]["multi_homed_ratio"],
        )

    async def test_unreachable_when_all_next_hops_blocked(self):
        await self._peer(
            "b.example", status=FederatedPeerStatus.BLOCKED, base_trust=Decimal("0.9")
        )
        await self._learn("b.example", "d.example", ["b.example", "d.example"])
        async with get_session(self._db_engine) as session:
            health = await fed_routing.network_health(session)
        # b is blocked → not eligible; d.example known via route but unreachable.
        self.assertIn("d.example", health["destinations"]["unreachable_domains"])
        self.assertEqual(health["destinations"]["reachable"], 0)


if __name__ == "__main__":
    unittest.main()
