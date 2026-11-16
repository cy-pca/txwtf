"""Origin-authority spoof-rejection across EVERY inbound federation path (Theme B).

These are anti-regression / audit proofs for the ORIGIN-AUTHORITY hardening: a
trusted, fully-authenticated peer must not be able to attribute an inbound object
to a domain it does not control. Each attacker case is constructed so that
REVERTING the corresponding origin-binding fix would make the test FAIL (the
spoof would be accepted). Every path also proves the LEGITIMATE same-origin
delivery still succeeds.

Security findings proven here (one inbound path each):

  * ``receive_remote_encrypted_dm`` (core/e2ee_federation.py) — a peer cannot
    inject an encrypted DM whose ``payload.sender`` domain differs from the
    envelope ``origin``, nor forge a **direct** delivery whose ``origin`` is a
    domain other than the authenticated peer. Both raise
    ``FederationAuthorityViolation``; nothing is stored or notified.
    Fix: the sender/origin binding + ``verify_origin_authority`` in
    ``receive_remote_encrypted_dm``.

  * ``receive_transfer`` (core/fed_value.py) — a peer cannot credit a local user
    from a transfer whose ``payload.sender`` domain differs from the envelope
    ``origin`` (spoofed transfer sender), nor from a forged direct-origin
    transfer. Rejected with ``FederationAuthorityViolation`` and **no credit** is
    applied. Fix: the financial-impact origin binding in ``receive_transfer``.

  * ``process_inbound`` flood-fill (core/propagation.py) — a validly-signed
    delivery from a trusted peer is rejected when its ``actor`` domain disagrees
    with ``origin`` (actor spoof) or when it forges a direct attribution to a
    foreign ``origin`` (origin spoof). Rejected with
    ``FederationAuthorityViolation``; the object is never cached. Fix: the
    ``verify_origin_authority`` + actor/origin binding in ``process_inbound``
    (distinct from the Delete/Update mutation-authority check already covered by
    test_federation_cache / test_federation_multidomain).

  * ``receive_remote_media_grant`` (core/media_federation.py) — a peer cannot
    inject an encrypted-media grant whose ``payload.owner`` domain differs from
    ``origin``, nor forge a direct grant attributed to a foreign ``origin``.
    Rejected with ``FederationAuthorityViolation`` before any grant row or
    notification is created. (This path was hardened last.) Fix: the owner/origin
    binding + ``verify_origin_authority`` in ``receive_remote_media_grant``.

  * ``import_advertisement`` (core/fed_routing.py) — an unknown neighbor (no
    established peering) or a below-trust neighbor cannot inject a route and
    hijack directed traffic (encrypted DMs / value transfers) toward itself; the
    advertisement is dropped (returns ``None``, no route learned). Fix: the
    entitlement / anti-hijack gate in ``import_advertisement``.

Run CI-style with file-backed SQLite (the multi-domain harness disposes engines,
which breaks bare in-memory SQLite):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/secfed.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/secfed.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_security_federation.py
"""

import base64
import os
from decimal import Decimal

from sqlmodel import func, select

from txwtf.core import e2ee_federation
from txwtf.core import fed_routing
from txwtf.core import fed_value
from txwtf.core import federation as fed
from txwtf.core import media_federation
from txwtf.core import propagation as prop
from txwtf.core import scrip
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedEncryptedMessage,
    FederatedMediaGrant,
    User,
)

# Reuse the established federation harnesses verbatim (do not invent a new one).
from tests.test_federation_multidomain import _MultiDomainTest
from tests.test_federation_propagation import PeerIdentity, _FederationDBTest
from tests.test_federation_routing import _RoutingDBTest


def _b64(nbytes: int) -> str:
    return base64.b64encode(os.urandom(nbytes)).decode("ascii")


# ===========================================================================
# 1. receive_remote_encrypted_dm — core/e2ee_federation.py
# ===========================================================================


class TestEncryptedDMOriginAuthority(_MultiDomainTest):
    """A trusted peer cannot attribute an inbound encrypted DM to a domain it
    does not control; a genuine same-origin relay is stored + notified."""

    DOMAINS = ["alpha.example", "beta.example"]

    def _dm_envelope(self, *, origin, sender, recipient, object_id=None):
        """Build an (unsigned) inbound encrypted-DM envelope destined for beta.

        The S2S endpoint verifies the transport/envelope signature *before*
        calling the receive function; these tests drive the receive function
        directly (as the media/e2ee suites do) with an explicit
        ``verified_peer_domain`` to exercise the origin-binding in isolation.
        """
        if object_id is None:
            object_id = fed.make_object_id(origin, e2ee_federation.E2EE_DM_OBJ_TYPE)
        payload = {
            "sender": sender,
            "recipient": recipient,
            "ciphertext": _b64(64),
            "wrapped_key": _b64(48),
            "header": _b64(40),
            "algorithm": "dr-v1",
            "conversation_ref": None,
        }
        return fed.build_envelope(
            object_id=object_id,
            origin=origin,
            activity=e2ee_federation.E2EE_DM_ACTIVITY,
            obj_type=e2ee_federation.E2EE_DM_OBJ_TYPE,
            actor=sender,
            audience=[recipient],
            payload=payload,
        )

    async def _count_inbound_dms(self, name, user_id):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            n = (
                await s.exec(
                    select(func.count())
                    .select_from(FederatedEncryptedMessage)
                    .where(
                        FederatedEncryptedMessage.direction == "in",
                        FederatedEncryptedMessage.local_user_id == user_id,
                    )
                )
            ).one()
        return int(n)

    async def test_spoofed_sender_domain_rejected(self):
        """authenticated peer=alpha, origin=alpha, but sender claims evil.example
        -> FederationAuthorityViolation, nothing stored."""
        bob = await self._mk_user("beta.example", "bob")
        env = self._dm_envelope(
            origin="alpha.example",
            sender="alice@evil.example",  # spoofed: not the envelope origin
            recipient="bob@beta.example",
        )
        beta = self.domains["beta.example"]
        with self.assertRaises(FederationError) as ctx:
            async with get_session(beta.engine) as s:
                await e2ee_federation.receive_remote_encrypted_dm(
                    s, env, verified_peer_domain="alpha.example"
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)
        self.assertEqual(await self._count_inbound_dms("beta.example", bob), 0)

    async def test_forged_direct_origin_rejected(self):
        """authenticated peer=alpha delivers directly (path=[origin]) but claims
        origin=victim.example (sender matches the forged origin) -> rejected."""
        bob = await self._mk_user("beta.example", "bob")
        env = self._dm_envelope(
            origin="victim.example",
            sender="alice@victim.example",  # sender==origin, but peer != origin
            recipient="bob@beta.example",
        )
        beta = self.domains["beta.example"]
        with self.assertRaises(FederationError) as ctx:
            async with get_session(beta.engine) as s:
                await e2ee_federation.receive_remote_encrypted_dm(
                    s, env, verified_peer_domain="alpha.example"
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)
        self.assertEqual(await self._count_inbound_dms("beta.example", bob), 0)

    async def test_legitimate_same_origin_delivery_succeeds(self):
        """authenticated peer=alpha, origin=alpha, sender=alice@alpha -> stored."""
        bob = await self._mk_user("beta.example", "bob")
        env = self._dm_envelope(
            origin="alpha.example",
            sender="alice@alpha.example",
            recipient="bob@beta.example",
        )
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            record = await e2ee_federation.receive_remote_encrypted_dm(
                s, env, verified_peer_domain="alpha.example"
            )
        self.assertEqual(record.direction, "in")
        self.assertEqual(record.sender, "alice@alpha.example")
        self.assertEqual(record.local_user_id, bob)
        self.assertEqual(await self._count_inbound_dms("beta.example", bob), 1)


# ===========================================================================
# 2. receive_transfer — core/fed_value.py
# ===========================================================================


async def _mk_user(session, username: str) -> int:
    """Create a bare local user (root context, no perms) and return its id."""
    with scrip._root_context(session):
        user = User(
            username=username,
            password="x",
            name=username,
            email=f"{username}@{_FederationDBTest.LOCAL_DOMAIN}",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    return user.id


class TestTransferOriginAuthority(_FederationDBTest):
    """A trusted peer cannot credit a local user for a transfer attributed to a
    domain it does not control; a genuine same-origin transfer credits."""

    async def _seed(self, base_trust=Decimal("0.8")):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=base_trust)
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            await _mk_user(session, "alice")
        return peer

    def _transfer_env(self, peer, *, origin, sender, amount="100", object_id=None):
        recipient = f"@alice@{self.LOCAL_DOMAIN}"
        if object_id is None:
            object_id = fed.make_object_id(origin, fed_value.TRANSFER_OBJ_TYPE)
        env = fed.build_envelope(
            object_id=object_id,
            origin=origin,
            activity=fed_value.TRANSFER_ACTIVITY,
            obj_type=fed_value.TRANSFER_OBJ_TYPE,
            actor=sender,
            audience=[recipient],
            payload={
                "sender": sender,
                "recipient": recipient,
                "currency": "SCRIP",
                "amount": amount,
                "memo": "hi",
            },
        )
        return peer.sign_envelope(env)

    async def _alice_balance(self):
        async with get_session(self._db_engine) as session:
            with scrip._root_context(session):
                bank = scrip.Bank(session)
                return await bank.balance(await bank.account("alice"), "SCRIP")

    async def test_spoofed_transfer_sender_rejected_no_credit(self):
        """origin=peer.example (the authenticated peer) but sender claims
        bank.example -> FederationAuthorityViolation, alice is not credited."""
        peer = await self._seed()
        env = self._transfer_env(
            peer,
            origin="peer.example",
            sender="@bob@bank.example",  # spoofed sender domain != origin
            amount="100",
        )
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            with self.assertRaises(FederationError) as ctx:
                await fed_value.receive_transfer(session, env, p)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthorityViolation
            )
        # No credit was applied.
        self.assertEqual(await self._alice_balance(), Decimal("0"))

    async def test_forged_direct_origin_transfer_rejected_no_credit(self):
        """sender matches a forged origin=bank.example, but the authenticated
        peer is peer.example (direct delivery) -> rejected, no credit."""
        peer = await self._seed()
        env = self._transfer_env(
            peer,
            origin="bank.example",  # a domain the peer does not control
            sender="@bob@bank.example",  # sender==origin, but peer != origin
            amount="100",
        )
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            with self.assertRaises(FederationError) as ctx:
                await fed_value.receive_transfer(session, env, p)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthorityViolation
            )
        self.assertEqual(await self._alice_balance(), Decimal("0"))

    async def test_legitimate_same_origin_transfer_credits(self):
        """origin=peer.example, sender=@bob@peer.example -> alice credited 100."""
        peer = await self._seed()
        env = self._transfer_env(
            peer,
            origin="peer.example",
            sender=f"@bob@{peer.domain}",
            amount="100",
        )
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            receipt = await fed_value.receive_transfer(session, env, p)
            self.assertEqual(receipt["credited_currency"], "SCRIP")
            self.assertEqual(Decimal(receipt["credited_amount"]), Decimal("100"))
        self.assertEqual(await self._alice_balance(), Decimal("100"))


# ===========================================================================
# 3. process_inbound flood-fill — core/propagation.py
# ===========================================================================


class TestFloodFillOriginAuthority(_FederationDBTest):
    """A validly-signed delivery from a trusted peer is rejected when it spoofs
    the actor or forges a direct attribution to a foreign origin; the object is
    never cached. (Distinct from the Delete/Update mutation-authority path.)"""

    async def _trusted_peer(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        return peer

    async def test_spoofed_actor_domain_rejected(self):
        """Signed by peer.example, origin=peer.example, but actor claims
        victim.example -> FederationAuthorityViolation, not stored."""
        peer = await self._trusted_peer()
        # origin is forced to peer.example by build_signed; only the actor lies.
        env = peer.build_signed(
            obj_type="post",
            activity="Create",
            actor="@mallory@victim.example",
            payload={"content": "spoofed actor"},
        )
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(session, env, local_domain=self.LOCAL_DOMAIN)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthorityViolation
            )
            self.assertFalse(await prop.seen_object(session, env["object_id"]))
            self.assertIsNone(await prop.get_object(session, env["object_id"]))

    async def test_forged_direct_origin_rejected(self):
        """Signed by peer.example but claims origin=victim.example on a direct
        delivery (path=[victim]) -> FederationAuthorityViolation, not stored."""
        peer = await self._trusted_peer()
        object_id = fed.make_object_id("victim.example", "post")
        env = fed.build_envelope(
            object_id=object_id,
            origin="victim.example",  # forged origin the signer does not speak for
            activity="Create",
            obj_type="post",
            actor="@bob@victim.example",  # actor matches the forged origin
            payload={"content": "forged origin"},
        )
        env = peer.sign_envelope(env)  # a real, valid signature from peer.example
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(session, env, local_domain=self.LOCAL_DOMAIN)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthorityViolation
            )
            self.assertFalse(await prop.seen_object(session, object_id))
            self.assertIsNone(await prop.get_object(session, object_id))

    async def test_legitimate_same_origin_create_accepted(self):
        """Signed by peer.example, origin=peer.example, actor=@bob@peer.example
        -> accepted and cached as a non-authoritative object."""
        peer = await self._trusted_peer()
        env = peer.build_signed(
            obj_type="post",
            activity="Create",
            actor=f"@bob@{peer.domain}",
            payload={"content": "legit"},
        )
        async with get_session(self._db_engine) as session:
            result = await prop.process_inbound(
                session, env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(result["status"], "accepted")
            obj = await prop.get_object(session, env["object_id"])
            self.assertIsNotNone(obj)
            self.assertFalse(obj.is_local)


# ===========================================================================
# 4. receive_remote_media_grant — core/media_federation.py
# ===========================================================================


class TestMediaGrantOriginAuthority(_MultiDomainTest):
    """A trusted peer cannot inject an encrypted-media grant attributed to a
    domain it does not control; a genuine same-origin grant is stored."""

    DOMAINS = ["alpha.example", "beta.example"]

    def _grant_envelope(self, *, origin, owner, grantee, object_id=None):
        if object_id is None:
            object_id = fed.make_object_id(
                origin, media_federation.MEDIA_GRANT_OBJ_TYPE
            )
        payload = {
            "owner": owner,
            "grantee": grantee,
            "origin_domain": origin,
            "media_object_id": 7,
            "cek_version": 1,
            "wrapped_cek": _b64(48),
            "wrap_algorithm": "crypto_box_seal",
            "grantee_identity_key_id": "bob-key-1",
        }
        return fed.build_envelope(
            object_id=object_id,
            origin=origin,
            activity=media_federation.MEDIA_GRANT_ACTIVITY,
            obj_type=media_federation.MEDIA_GRANT_OBJ_TYPE,
            actor=owner,
            audience=[grantee],
            payload=payload,
        )

    async def _count_inbound_grants(self, name, user_id):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            n = (
                await s.exec(
                    select(func.count())
                    .select_from(FederatedMediaGrant)
                    .where(
                        FederatedMediaGrant.direction == "in",
                        FederatedMediaGrant.local_user_id == user_id,
                    )
                )
            ).one()
        return int(n)

    async def test_spoofed_owner_domain_rejected(self):
        """authenticated peer=alpha, origin=alpha, but owner claims evil.example
        -> FederationAuthorityViolation, no grant stored or notified."""
        bob = await self._mk_user("beta.example", "bob")
        env = self._grant_envelope(
            origin="alpha.example",
            owner="@alice@evil.example",  # spoofed owner domain != origin
            grantee="@bob@beta.example",
        )
        beta = self.domains["beta.example"]
        with self.assertRaises(FederationError) as ctx:
            async with get_session(beta.engine) as s:
                await media_federation.receive_remote_media_grant(
                    s, env, verified_peer_domain="alpha.example"
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)
        self.assertEqual(await self._count_inbound_grants("beta.example", bob), 0)

    async def test_forged_direct_origin_grant_rejected(self):
        """authenticated peer=alpha delivers directly but claims
        origin=victim.example (owner matches the forged origin) -> rejected."""
        bob = await self._mk_user("beta.example", "bob")
        env = self._grant_envelope(
            origin="victim.example",
            owner="@alice@victim.example",  # owner==origin, but peer != origin
            grantee="@bob@beta.example",
        )
        beta = self.domains["beta.example"]
        with self.assertRaises(FederationError) as ctx:
            async with get_session(beta.engine) as s:
                await media_federation.receive_remote_media_grant(
                    s, env, verified_peer_domain="alpha.example"
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)
        self.assertEqual(await self._count_inbound_grants("beta.example", bob), 0)

    async def test_legitimate_same_origin_grant_stored(self):
        """authenticated peer=alpha, origin=alpha, owner=alice@alpha -> stored."""
        bob = await self._mk_user("beta.example", "bob")
        env = self._grant_envelope(
            origin="alpha.example",
            owner="@alice@alpha.example",
            grantee="@bob@beta.example",
        )
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            grant = await media_federation.receive_remote_media_grant(
                s, env, verified_peer_domain="alpha.example"
            )
        self.assertEqual(grant.direction, "in")
        self.assertEqual(grant.origin_domain, "alpha.example")
        self.assertEqual(grant.owner, "@alice@alpha.example")
        self.assertEqual(grant.local_user_id, bob)
        self.assertEqual(await self._count_inbound_grants("beta.example", bob), 1)


# ===========================================================================
# 5. import_advertisement — core/fed_routing.py
# ===========================================================================


class TestRouteImportOriginAuthority(_RoutingDBTest):
    """An unknown or below-trust neighbor cannot inject a route (and hijack
    directed DM / value traffic); an established trusted neighbor can."""

    async def test_unknown_neighbor_cannot_inject_route(self):
        """A domain with no established peering advertises reachability to a
        victim destination -> dropped (None); no route learned."""
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="attacker.example",  # never registered as a peer
                dest_domain="victim.example",
                as_path=["attacker.example", "victim.example"],
            )
            self.assertIsNone(route)
            self.assertIsNone(await fed_routing.best_route(session, "victim.example"))
            self.assertEqual(
                await fed_routing.list_routes(session, dest_domain="victim.example"),
                [],
            )
            # No usable next hop toward the hijack target.
            self.assertEqual(
                await fed_routing.ranked_next_hops(session, "victim.example"), []
            )

    async def test_below_trust_neighbor_cannot_inject_route(self):
        """A registered but below-trust neighbor's advertisement is ignored."""
        await self._peer("lowtrust.example", base_trust=Decimal("0.1"))  # < floor 0.2
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="lowtrust.example",
                dest_domain="victim.example",
                as_path=["lowtrust.example", "victim.example"],
            )
            self.assertIsNone(route)
            self.assertIsNone(await fed_routing.best_route(session, "victim.example"))
            self.assertEqual(
                await fed_routing.list_routes(session, dest_domain="victim.example"),
                [],
            )

    async def test_legitimate_trusted_neighbor_learns_route(self):
        """An established, trusted neighbor's advertisement is accepted."""
        await self._peer("good.example", base_trust=Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="good.example",
                dest_domain="dest.example",
                as_path=["good.example", "dest.example"],
            )
            self.assertIsNotNone(route)
            self.assertEqual(route.next_hop, "good.example")
            best = await fed_routing.best_route(session, "dest.example")
            self.assertIsNotNone(best)
            self.assertEqual(best.next_hop, "good.example")
