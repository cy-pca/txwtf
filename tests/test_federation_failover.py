"""
Multi-homed federation failover integration test — larger network, route
failover when a node goes down.

Boots **four** complete tx.wtf domains in-process wired as a *diamond* so the
two edge domains are **multi-homed** with respect to each other::

              a.example
             /         \\
        b.example     c.example
             \\         /
              d.example

``a`` and ``d`` are **not** directly connected; ``a`` reaches ``d`` through
*either* ``b`` *or* ``c``. This exercises the routing layer's whole point —
surviving a node outage:

  * **route convergence & multi-homing** — after route-advertisement exchange
    ``a`` learns *two* independent routes to ``d`` (via ``b`` and via ``c``);
    the network-health projection reports ``d`` as multi-homed;
  * **encrypted-DM failover** — with the primary transit node ``b`` taken down
    (suspended + its routes withdrawn), an encrypted DM alice@a → dave@d still
    reaches ``d`` by reconverging onto the surviving ``a → c → d`` path;
  * **value-transfer failover** — a currency transfer alice@a → dave@d likewise
    settles over the backup correspondent ``c`` once ``b`` is down.

Run CI-style with file-backed SQLite (each domain uses its own file):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedfo.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedfo.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_failover.py
"""

from decimal import Decimal

from sqlmodel import select

from txwtf.core import e2ee_federation
from txwtf.core import fed_routing
from txwtf.core import fed_value
from txwtf.core import federation as fed
from txwtf.core import scrip
from txwtf.core import trust
from txwtf.core.db import get_session
from txwtf.core.model import (
    FederatedEncryptedMessage,
    FederatedPeerStatus,
    FederatedTransferStatus,
)

from tests.test_federation_multidomain import _MultiDomainTest
from tests.test_federation_multihop import _LineTopologyTest, _b64


class _DiamondTopologyTest(_LineTopologyTest):
    """Four domains wired as a diamond so a<->d is multi-homed (a—b—d, a—c—d)."""

    DOMAINS = ["a.example", "b.example", "c.example", "d.example"]

    LINKS = {
        "a.example": {"b.example", "c.example"},
        "b.example": {"a.example", "d.example"},
        "c.example": {"a.example", "d.example"},
        "d.example": {"b.example", "c.example"},
    }

    async def _take_down(self, on_domain, down_domain):
        """Simulate ``down_domain`` going offline from ``on_domain``'s point of
        view: suspend the peer (so it is no longer an eligible next hop) and
        withdraw every route learned through it, forcing best-path
        reconvergence onto the surviving neighbor."""
        d = self.domains[on_domain]
        async with get_session(d.engine) as s:
            peer = await fed.get_peer(s, down_domain)
            peer.status = FederatedPeerStatus.SUSPENDED
            s.add(peer)
            await s.commit()
        async with get_session(d.engine) as s:
            withdrawn = await fed_routing.withdraw_via(s, down_domain)
        return withdrawn


class TestDiamondConvergence(_DiamondTopologyTest):
    async def test_a_is_multi_homed_to_d(self):
        await self._converge_routes(rounds=3)
        a = self.domains["a.example"]
        async with get_session(a.engine) as s:
            routes = await fed_routing.list_routes(s, dest_domain="d.example")
            next_hops = sorted(r.next_hop for r in routes)
            self.assertEqual(next_hops, ["b.example", "c.example"])
            best = await fed_routing.best_route(s, "d.example")
            self.assertIsNotNone(best, "a did not select a best route to d")
            self.assertIn(best.next_hop, {"b.example", "c.example"})
            # Two independent next hops → the destination is multi-homed.
            ranked = await fed_routing.ranked_next_hops(s, "d.example")
            self.assertEqual(len(ranked), 2)

            health = await fed_routing.network_health(s)
        self.assertGreaterEqual(health["destinations"]["multi_homed"], 1)
        self.assertGreater(health["resilience"]["multi_homed_ratio"], 0.0)
        self.assertEqual(health["destinations"]["unreachable"], 0)

    async def test_health_reports_single_homed_after_node_down(self):
        await self._converge_routes(rounds=3)
        a = self.domains["a.example"]
        async with get_session(a.engine) as s:
            before = await fed_routing.network_health(s)
        self.assertGreaterEqual(before["destinations"]["multi_homed"], 1)

        await self._take_down("a.example", "b.example")

        async with get_session(a.engine) as s:
            after = await fed_routing.network_health(s)
            # d is still reachable, now only via c (single-homed).
            best = await fed_routing.best_route(s, "d.example")
            self.assertIsNotNone(best, "d became unreachable after b went down")
            self.assertEqual(best.next_hop, "c.example")
        self.assertIn("d.example", after["destinations"]["single_homed_domains"])
        self.assertGreaterEqual(after["routes"]["withdrawn"], 1)
        self.assertLess(
            after["resilience"]["multi_homed_ratio"],
            before["resilience"]["multi_homed_ratio"],
        )


class TestEncryptedDMFailover(_DiamondTopologyTest):
    async def test_dm_reaches_d_via_c_after_b_down(self):
        await self._converge_routes(rounds=3)
        alice = await self._mk_user("a.example", "alice")
        dave = await self._mk_user("d.example", "dave")

        # Primary transit node b goes down; a must reconverge onto a→c→d.
        await self._take_down("a.example", "b.example")
        a = self.domains["a.example"]
        async with get_session(a.engine) as s:
            best = await fed_routing.best_route(s, "d.example")
            self.assertEqual(best.next_hop, "c.example")

        ciphertext = _b64(64)
        wrapped_key = _b64(48)
        header = _b64(32)

        e2ee_federation.set_relay_transport(self._dm_deliver)
        try:
            async with get_session(a.engine) as s:
                await e2ee_federation.send_remote_encrypted_dm(
                    s,
                    from_user_id=alice,
                    to_actor="dave@d.example",
                    ciphertext=ciphertext,
                    wrapped_key=wrapped_key,
                    header=header,
                    conversation_ref="conv-fo",
                    deliver=self._dm_deliver,
                )
        finally:
            e2ee_federation.set_relay_transport(None)

        # dave@d received the opaque DM intact via the backup path.
        d = self.domains["d.example"]
        async with get_session(d.engine) as s:
            rows = (
                await s.exec(
                    select(FederatedEncryptedMessage).where(
                        FederatedEncryptedMessage.direction == "in"
                    )
                )
            ).all()
            self.assertEqual(len(rows), 1)
            msg = rows[0]
            self.assertEqual(msg.recipient, "dave@d.example")
            self.assertEqual(msg.sender, "alice@a.example")
            self.assertEqual(msg.ciphertext, ciphertext)
            self.assertEqual(msg.local_user_id, dave)

        # The downed node b never saw the ciphertext.
        b = self.domains["b.example"]
        async with get_session(b.engine) as s:
            b_rows = (await s.exec(select(FederatedEncryptedMessage))).all()
            self.assertEqual(len(b_rows), 0, "downed node must not carry the DM")


class TestValueTransferFailover(_DiamondTopologyTest):
    async def _ensure_scrip_all(self):
        for name in self.DOMAINS:
            d = self.domains[name]
            async with get_session(d.engine) as s:
                await scrip.ensure_scrip_currency(s)

    async def _scrip_balance(self, name, uid):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            return await scrip.get_scrip_balance(s, uid)

    async def test_transfer_settles_via_c_after_b_down(self):
        await self._ensure_scrip_all()
        await self._converge_routes(rounds=3)

        alice = await self._mk_user("a.example", "alice")
        dave = await self._mk_user("d.example", "dave")
        await self._fund("a.example", alice, 500)
        start_dave = await self._scrip_balance("d.example", dave)

        # Take the primary correspondent b down; value must settle through c.
        await self._take_down("a.example", "b.example")
        a = self.domains["a.example"]
        async with get_session(a.engine) as s:
            best = await fed_routing.best_route(s, "d.example")
            self.assertEqual(best.next_hop, "c.example")

        fed_value.set_relay_transport(self._dm_deliver)
        try:
            async with get_session(a.engine) as s:
                record = await fed_value.send_transfer(
                    s,
                    from_user_id=alice,
                    from_actor="@alice@a.example",
                    to_actor="@dave@d.example",
                    amount=Decimal("100"),
                    currency="SCRIP",
                    deliver=self._dm_deliver,
                )
                self.assertEqual(record.status, FederatedTransferStatus.SETTLED)
                self.assertEqual(record.recipient_domain, "d.example")
        finally:
            fed_value.set_relay_transport(None)

        # alice debited 100 on a; the escrow flowed toward the surviving
        # correspondent c (not the downed b).
        self.assertEqual(await self._scrip_balance("a.example", alice), Decimal("400"))
        async with get_session(a.engine) as s:
            c_reserve = await fed_value.get_reserve_balance(s, "c.example", "SCRIP")
            b_reserve = await fed_value.get_reserve_balance(s, "b.example", "SCRIP")
            self.assertEqual(c_reserve, Decimal("100"))
            self.assertEqual(b_reserve, Decimal("0"))

        # c passed the value through to d; dave credited 100.
        self.assertEqual(
            await self._scrip_balance("d.example", dave),
            start_dave + Decimal("100"),
        )


class TestNetworkWideBan(_DiamondTopologyTest):
    """A domain banned/defederated across the whole network is dropped by every
    route on every surviving domain (as if kicked off the network)."""

    async def _ban_domain(self, banned):
        """Defederate ``banned`` on every other domain: block it as a direct
        peer and withdraw every route *to* it and *through* it."""
        for name, dom in self.domains.items():
            if name == banned:
                continue
            async with get_session(dom.engine) as s:
                peer = await fed.get_peer(s, banned)
                if peer is not None:
                    peer.status = FederatedPeerStatus.BLOCKED
                    s.add(peer)
                    await s.commit()
            async with get_session(dom.engine) as s:
                await fed_routing.withdraw_via(s, banned)
                await fed_routing.withdraw_dest(s, banned)

    async def test_banned_domain_dropped_by_all_routes(self):
        await self._converge_routes(rounds=3)
        # Before the ban, a is multi-homed to d and b/c reach d directly.
        a = self.domains["a.example"]
        async with get_session(a.engine) as s:
            self.assertIsNotNone(await fed_routing.best_route(s, "d.example"))
            self.assertEqual(len(await fed_routing.ranked_next_hops(s, "d.example")), 2)

        await self._ban_domain("d.example")

        # After the ban, no surviving domain has any route or next hop to d.
        for name in ("a.example", "b.example", "c.example"):
            dom = self.domains[name]
            async with get_session(dom.engine) as s:
                self.assertIsNone(
                    await fed_routing.best_route(s, "d.example"),
                    f"{name} still selects a route to the banned domain",
                )
                self.assertEqual(
                    await fed_routing.ranked_next_hops(s, "d.example"),
                    [],
                    f"{name} still has a usable next hop to the banned domain",
                )
                # The banned domain is no longer a known/reachable destination.
                health = await fed_routing.network_health(s)
                self.assertNotIn(
                    "d.example", health["destinations"]["single_homed_domains"]
                )

    async def test_banned_domain_inbound_rejected(self):
        await self._converge_routes(rounds=3)
        await self._ban_domain("d.example")

        # The banned domain tries to push a public post to its former neighbor
        # b; b now refuses it (peer blocked → HTTP 403).
        signed = await self._sign_envelope_as(
            "d.example",
            obj_type="post",
            activity="Create",
            actor="@dave@d.example",
            payload={"content": "let me back in"},
        )
        resp = await self._push("d.example", "b.example", signed)
        self.assertEqual(resp.status_code, 403)
        # And the object was never stored on b.
        n = await self._count_object("b.example", signed["object_id"])
        self.assertEqual(n, 0)


class TestTrustWeightThreshold(_MultiDomainTest):
    """An admin lowering a peer's trust *weight* below the acceptance floor
    causes that peer's messages to be blocked — there is a hard threshold."""

    DOMAINS = ["alpha.example", "beta.example"]

    async def _set_weight(self, on_domain, peer_domain, weight):
        """Simulate an admin setting the peer's base-trust weight, then
        recomputing effective trust (exactly what the admin endpoint does)."""
        d = self.domains[on_domain]
        async with get_session(d.engine) as s:
            peer = await fed.get_peer(s, peer_domain)
            peer.base_trust = Decimal(str(weight))
            s.add(peer)
            await trust.recompute_peer_trust(s, peer, do_commit=True)
            return peer.effective_trust

    async def _push_post_from(self, from_domain, to_domain):
        signed = await self._sign_envelope_as(
            from_domain,
            obj_type="post",
            activity="Create",
            actor="@bob@" + from_domain,
            payload={"content": "hello " + to_domain},
        )
        resp = await self._push(from_domain, to_domain, signed)
        return resp, signed

    async def test_messages_blocked_below_trust_threshold(self):
        floor = float(trust.trust_floor())  # 0.2 by default

        # Baseline: the mesh trust weight (0.85) is well above the floor, so a
        # post from beta is accepted by alpha.
        resp, signed = await self._push_post_from("beta.example", "alpha.example")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("status"), "accepted")
        self.assertEqual(
            await self._count_object("alpha.example", signed["object_id"]), 1
        )

        # Admin on alpha lowers beta's weight to just *above* the floor: still
        # accepted (threshold is inclusive at the floor).
        eff = await self._set_weight("alpha.example", "beta.example", 0.25)
        self.assertGreaterEqual(float(eff), floor)
        resp, signed = await self._push_post_from("beta.example", "alpha.example")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("status"), "accepted")

        # Admin marks beta as bad — weight drops *below* the floor. Now beta's
        # messages are blocked (untrusted peer → HTTP 403) and never stored.
        eff = await self._set_weight("alpha.example", "beta.example", 0.10)
        self.assertLess(float(eff), floor)
        resp, signed = await self._push_post_from("beta.example", "alpha.example")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            await self._count_object("alpha.example", signed["object_id"]), 0
        )

        # Raising the weight back above the floor re-admits beta.
        eff = await self._set_weight("alpha.example", "beta.example", 0.80)
        self.assertGreaterEqual(float(eff), floor)
        resp, signed = await self._push_post_from("beta.example", "alpha.example")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("status"), "accepted")

    async def test_below_threshold_peer_dropped_from_relay_fanout(self):
        # A peer below the trust floor is also excluded as an outbound relay
        # target, so alpha will not forward content toward a distrusted beta.
        await self._set_weight("alpha.example", "beta.example", 0.10)
        from txwtf.core import propagation as prop

        signed = await self._make_local(
            "alpha.example",
            obj_type="post",
            activity="Create",
            actor="@carol@alpha.example",
            payload={"content": "who can hear me"},
        )
        d = self.domains["alpha.example"]
        async with get_session(d.engine) as s:
            targets = await prop.select_relay_targets(
                s, signed, local_domain="alpha.example"
            )
        self.assertNotIn("beta.example", [p.domain for p in targets])
