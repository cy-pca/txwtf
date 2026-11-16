"""
Multi-hop federation routing integration test — BGP-inspired path vector.

Boots **three** complete tx.wtf domains in-process in a *line* topology::

    a.example <-> b.example <-> c.example

``a`` and ``c`` are **not** directly connected, so anything sent between them
must transit ``b``. This exercises the path-vector routing layer end to end:

  * **route convergence** — after one round of route-advertisement exchange
    over the real signed ``/federation/routes`` endpoint, ``a`` learns a route
    to ``c`` (via ``b``) and vice-versa;
  * **multi-hop encrypted DM** — alice@a sends an opaque encrypted DM to
    carol@c; it is relayed a→b→c using the selected best path, carol receives
    it and is notified, the ciphertext matches byte-for-byte, and the transit
    node ``b`` never stores a decrypted message (it cannot read the payload);
  * **public content still floods multi-hop** — a public post authored on ``a``
    still reaches ``c`` through ``b`` (regression guard for the flood-fill
    engine alongside the new directed routing).

Run CI-style with file-backed SQLite (each domain uses its own file):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedmh.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedmh.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_multihop.py
"""

import base64
import os
from decimal import Decimal

from sqlmodel import func, select

from txwtf.core import e2ee_federation
from txwtf.core import fed_routing
from txwtf.core import fed_value
from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core import scrip
from txwtf.core.db import get_session
from txwtf.core.model import (
    FederatedEncryptedMessage,
    FederatedObject,
    FederatedPeerStatus,
    FederatedTransfer,
    FederatedTransferStatus,
    FederationPeeringPolicy,
    Notification,
    NotificationType,
)

from tests.test_federation_multidomain import _MultiDomainTest, _safe_json


def _b64(nbytes: int) -> str:
    return base64.b64encode(os.urandom(nbytes)).decode("ascii")


class _LineTopologyTest(_MultiDomainTest):
    """Three domains wired as a line: a—b—c (a and c are not direct peers)."""

    DOMAINS = ["a.example", "b.example", "c.example"]

    # Adjacency: each domain's set of direct neighbors.
    LINKS = {
        "a.example": {"b.example"},
        "b.example": {"a.example", "c.example"},
        "c.example": {"b.example"},
    }

    async def _mesh(self):
        """Wire only adjacent domains as peers (line topology, not full mesh)."""
        keys = {}
        for name, d in self.domains.items():
            async with get_session(d.engine) as s:
                _, pub = await fed.get_or_create_signing_key(s)
            keys[name] = (pub, fed.build_key_id(name, pub))
        for a_name, a in self.domains.items():
            async with get_session(a.engine) as s:
                for b_name in self.LINKS[a_name]:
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

    async def _route_deliver(self, url, body, headers):
        """Transport for route-advertisement exchange: repost canonical bytes so
        the detached request signature verifies on the receiving domain."""
        client, path = self._route(url)
        raw = fed._canonical_bytes(body)
        h = dict(headers)
        h["content-type"] = "application/json"
        resp = await client.post(path, content=raw, headers=h)
        return {
            "ok": resp.is_success,
            "status_code": resp.status_code,
            "body": _safe_json(resp),
        }

    async def _dm_deliver(self, url, envelope, headers):
        """Transport for encrypted-DM hops (first hop + transit): repost the
        canonical bytes the signer hashed so the detached signature verifies."""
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

    async def _converge_routes(self, rounds=2):
        """Run route-advertisement exchange on every domain for a few rounds so
        reachability propagates across the whole line."""
        for _ in range(rounds):
            for name, d in self.domains.items():
                async with get_session(d.engine) as s:
                    await fed_routing.exchange_routes(s, deliver=self._route_deliver)


class TestMultiHopRouting(_LineTopologyTest):
    async def test_routes_converge_across_line(self):
        await self._converge_routes()
        # a should have learned a route to c via b.
        a = self.domains["a.example"]
        async with get_session(a.engine) as s:
            best = await fed_routing.best_route(s, "c.example")
            self.assertIsNotNone(best, "a did not learn a route to c")
            self.assertEqual(best.next_hop, "b.example")
            self.assertEqual(best.path_length, 2)
        # c should symmetrically have learned a route to a via b.
        c = self.domains["c.example"]
        async with get_session(c.engine) as s:
            best = await fed_routing.best_route(s, "a.example")
            self.assertIsNotNone(best, "c did not learn a route to a")
            self.assertEqual(best.next_hop, "b.example")

    async def test_encrypted_dm_relayed_a_to_c_via_b(self):
        await self._converge_routes()
        alice = await self._mk_user("a.example", "alice")
        carol = await self._mk_user("c.example", "carol")

        ciphertext = _b64(64)
        wrapped_key = _b64(48)
        header = _b64(32)

        # Route the first hop (a→b) explicitly; b's transit onward hop (b→c)
        # uses the module-level relay transport.
        e2ee_federation.set_relay_transport(self._dm_deliver)
        try:
            a = self.domains["a.example"]
            async with get_session(a.engine) as s:
                await e2ee_federation.send_remote_encrypted_dm(
                    s,
                    from_user_id=alice,
                    to_actor="carol@c.example",
                    ciphertext=ciphertext,
                    wrapped_key=wrapped_key,
                    header=header,
                    conversation_ref="conv-1",
                    deliver=self._dm_deliver,
                )
        finally:
            e2ee_federation.set_relay_transport(None)

        # carol@c received the opaque DM, stored inbound, byte-for-byte intact.
        c = self.domains["c.example"]
        async with get_session(c.engine) as s:
            rows = (
                await s.exec(
                    select(FederatedEncryptedMessage).where(
                        FederatedEncryptedMessage.direction == "in"
                    )
                )
            ).all()
            self.assertEqual(len(rows), 1)
            msg = rows[0]
            self.assertEqual(msg.recipient, "carol@c.example")
            self.assertEqual(msg.sender, "alice@a.example")
            self.assertEqual(msg.ciphertext, ciphertext)
            self.assertEqual(msg.wrapped_key, wrapped_key)
            self.assertEqual(msg.local_user_id, carol)
            # carol was notified.
            notes = (
                await s.exec(
                    select(Notification).where(
                        Notification.user_id == carol,
                        Notification.notification_type
                        == NotificationType.FEDERATED_DIRECT_MESSAGE,
                    )
                )
            ).all()
            self.assertEqual(len(notes), 1)

        # b transited the ciphertext but never stored a decrypted message: it
        # holds only the opaque seen-set entry, no FederatedEncryptedMessage row.
        b = self.domains["b.example"]
        async with get_session(b.engine) as s:
            dm_rows = (
                await s.exec(
                    select(func.count()).select_from(FederatedEncryptedMessage)
                )
            ).one()
            self.assertEqual(int(dm_rows), 0, "transit node must not store the DM")
            seen = (
                await s.exec(select(func.count()).select_from(FederatedObject))
            ).one()
            self.assertGreaterEqual(
                int(seen), 1, "transit node should dedup by seen-set"
            )

    async def test_public_post_floods_a_to_c_via_b(self):
        """Regression guard: public content still reaches c through b."""
        # Author a public post on a and flood it across the line topology.
        signed = await self._make_local(
            "a.example",
            obj_type="post",
            activity="Create",
            actor="@alice@a.example",
            payload={"content": "hello federation"},
        )
        await self._gossip("a.example", signed)

        # c has the object (reached via b, since a and c are not direct peers).
        n = await self._count_object("c.example", signed["object_id"])
        self.assertEqual(n, 1, "public post did not reach c via b")
        # b, the transit node, also cached it.
        nb = await self._count_object("b.example", signed["object_id"])
        self.assertEqual(nb, 1)


class TestMultiHopValueTransfer(_LineTopologyTest):
    """Currency moves a→c through the correspondent b (a and c aren't peers)."""

    async def _ensure_scrip_all(self):
        for name in self.DOMAINS:
            d = self.domains[name]
            async with get_session(d.engine) as s:
                await scrip.ensure_scrip_currency(s)

    async def _scrip_balance(self, name, uid):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            return await scrip.get_scrip_balance(s, uid)

    async def test_transfer_relayed_a_to_c_via_b(self):
        await self._ensure_scrip_all()
        await self._converge_routes()

        alice = await self._mk_user("a.example", "alice")
        carol = await self._mk_user("c.example", "carol")
        await self._fund("a.example", alice, 500)

        start_carol = await self._scrip_balance("c.example", carol)

        # b transits the onward hop via the module-level relay transport; the
        # first hop a→b uses the injected deliver.
        fed_value.set_relay_transport(self._dm_deliver)
        try:
            a = self.domains["a.example"]
            async with get_session(a.engine) as s:
                record = await fed_value.send_transfer(
                    s,
                    from_user_id=alice,
                    from_actor="@alice@a.example",
                    to_actor="@carol@c.example",
                    amount=Decimal("100"),
                    currency="SCRIP",
                    deliver=self._dm_deliver,
                )
                self.assertEqual(record.status, FederatedTransferStatus.SETTLED)
                self.assertEqual(record.recipient_domain, "c.example")
        finally:
            fed_value.set_relay_transport(None)

        # alice debited 100 on a; nostro toward b holds +100.
        self.assertEqual(await self._scrip_balance("a.example", alice), Decimal("400"))
        async with get_session(self.domains["a.example"].engine) as s:
            self.assertEqual(
                await fed_value.get_reserve_balance(s, "b.example", "SCRIP"),
                Decimal("100"),
            )

        # b passed the value through: vostro with a drawn -100, nostro to c +100
        # (its own books stay balanced — b neither gains nor loses).
        async with get_session(self.domains["b.example"].engine) as s:
            a_reserve = await fed_value.get_reserve_balance(s, "a.example", "SCRIP")
            c_reserve = await fed_value.get_reserve_balance(s, "c.example", "SCRIP")
            self.assertEqual(a_reserve, Decimal("-100"))
            self.assertEqual(c_reserve, Decimal("100"))
            # b recorded a transit leg, not an inbound credit.
            rows = (
                await s.exec(
                    select(FederatedTransfer).where(
                        FederatedTransfer.direction == "transit"
                    )
                )
            ).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].status, FederatedTransferStatus.SETTLED)

        # carol credited 100 on c.
        self.assertEqual(
            await self._scrip_balance("c.example", carol), start_carol + Decimal("100")
        )
