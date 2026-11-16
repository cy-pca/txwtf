"""Relayed federation envelopes must carry the origin's own signature, and
route advertisements cannot claim a path to a domain we peer with directly.

- The origin signs the fields no relay changes (``origin_signature``). A
  relaying peer re-signs the envelope but keeps that signature, and a relay is
  accepted only when it verifies against the origin's key. A trusted peer can
  no longer forge ``path=[victim, itself]`` to attribute an object to another
  domain.
- The origin's key comes from our own key, a known peer's key, or the origin's
  published ``/federation/keys/<fingerprint>``, checked against the
  fingerprint in the key id.
- Only a destination itself may advertise a route to it when we reach it over
  a direct, eligible peering.
"""

import unittest
from decimal import Decimal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from txwtf.core import fed_routing
from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import FederatedPeerStatus, FederationRoute

from tests.test_federation_multidomain import _MultiDomainTest
from tests.test_federation_routing import _RoutingDBTest


def _key(domain):
    priv = Ed25519PrivateKey.generate()
    pub = fed._public_pem(priv)
    return priv, pub, fed.build_key_id(domain, pub)


def _envelope(origin, **kw):
    return fed.build_envelope(
        object_id=fed.make_object_id(origin, "post"),
        origin=origin,
        activity="Create",
        obj_type="post",
        actor=kw.pop("actor", f"@alice@{origin}"),
        payload=kw.pop("payload", {"content": "hello"}),
        **kw,
    )


def _relay(envelope, relay_domain, relay_priv, relay_key_id):
    return fed.sign_envelope(
        prop.advance_envelope(envelope, relay_domain), relay_priv, relay_key_id
    )


class TestOriginSignature(unittest.TestCase):
    def setUp(self):
        self.o_priv, self.o_pub, self.o_kid = _key("origin.example")
        self.r_priv, self.r_pub, self.r_kid = _key("relay.example")

    def test_origin_signs_and_relay_keeps_it(self):
        env = fed.sign_envelope(_envelope("origin.example"), self.o_priv, self.o_kid)
        self.assertEqual(env["origin_signature"]["key_id"], self.o_kid)
        relayed = _relay(env, "relay.example", self.r_priv, self.r_kid)
        self.assertEqual(relayed["origin_signature"], env["origin_signature"])
        self.assertEqual(relayed["signature"]["key_id"], self.r_kid)
        self.assertTrue(fed.verify_envelope(relayed, self.r_pub))
        self.assertTrue(fed.verify_origin_signature(relayed, self.o_pub))

    def test_relay_does_not_add_an_origin_signature(self):
        env = fed.sign_envelope(_envelope("origin.example"), self.r_priv, self.r_kid)
        self.assertNotIn("origin_signature", env)

    def test_changed_authorship_fields_break_the_origin_signature(self):
        env = fed.sign_envelope(_envelope("origin.example"), self.o_priv, self.o_kid)
        for field, value in (
            ("actor", "@mallory@origin.example"),
            ("digest", fed.content_digest({"content": "swapped"})),
            ("audience", ["@bob@else.example"]),
            ("activity", "Delete"),
        ):
            tampered = dict(env, **{field: value})
            self.assertFalse(fed.verify_origin_signature(tampered, self.o_pub), field)
        self.assertFalse(fed.verify_origin_signature(env, self.r_pub))

    def test_relay_needs_a_valid_origin_signature(self):
        signed = fed.sign_envelope(_envelope("origin.example"), self.o_priv, self.o_kid)
        relayed = _relay(signed, "relay.example", self.r_priv, self.r_kid)
        fed.verify_origin_authority(
            relayed,
            verified_peer_domain="relay.example",
            origin_public_key=self.o_pub,
        )

        cases = {
            "no key": dict(origin_public_key=None),
            "wrong key": dict(origin_public_key=self.r_pub),
        }
        for name, kw in cases.items():
            with self.assertRaises(FederationError, msg=name) as ctx:
                fed.verify_origin_authority(
                    relayed, verified_peer_domain="relay.example", **kw
                )
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthorityViolation
            )

    def test_forged_relay_path_is_refused(self):
        """The relay builds an envelope for origin=victim with path
        [victim, relay] and signs it itself: the old path check passes, the
        origin signature is missing."""
        forged = _envelope("victim.example")
        forged["path"] = ["victim.example", "relay.example"]
        forged = fed.sign_envelope(forged, self.r_priv, self.r_kid)
        with self.assertRaises(FederationError) as ctx:
            fed.verify_origin_authority(
                forged,
                verified_peer_domain="relay.example",
                origin_public_key=self.o_pub,
            )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)

        # Nor can the relay sign as the victim with its own key.
        forged["origin_signature"] = {
            "key_id": "victim.example/keys/" + fed.key_fingerprint(self.r_pub),
            "alg": fed.SIGNATURE_ALG,
            "sig": fed.sign_envelope(
                dict(forged, origin="relay.example"), self.r_priv, self.r_kid
            )["origin_signature"]["sig"],
        }
        _v_priv, v_pub, _v_kid = _key("victim.example")
        with self.assertRaises(FederationError):
            fed.verify_origin_authority(
                forged,
                verified_peer_domain="relay.example",
                origin_public_key=v_pub,
            )

    def test_direct_delivery_is_unchanged(self):
        env = fed.sign_envelope(_envelope("relay.example"), self.r_priv, self.r_kid)
        fed.verify_origin_authority(env, verified_peer_domain="relay.example")


class TestRelayedObjectAcrossTheMesh(_MultiDomainTest):
    """alpha relays objects to beta. gamma is a third domain beta also knows."""

    DOMAINS = ["alpha.example", "beta.example", "gamma.example"]

    async def _process_at_beta(self, envelope):
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            return await prop.process_inbound(s, envelope, local_domain="beta.example")

    async def _alpha_key(self):
        async with get_session(self.domains["alpha.example"].engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
        return priv, fed.build_key_id("alpha.example", pub)

    async def test_genuine_relay_is_accepted(self):
        env = await self._sign_envelope_as("gamma.example", actor="@gina@gamma.example")
        priv, kid = await self._alpha_key()
        relayed = _relay(env, "alpha.example", priv, kid)
        result = await self._process_at_beta(relayed)
        self.assertEqual(result["status"], "accepted", result)

    async def test_trusted_peer_cannot_forge_another_origin(self):
        priv, kid = await self._alpha_key()
        forged = _envelope("gamma.example", actor="@gina@gamma.example")
        forged["path"] = ["gamma.example", "alpha.example"]
        forged = fed.sign_envelope(forged, priv, kid)
        with self.assertRaises(FederationError) as ctx:
            await self._process_at_beta(forged)
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationAuthorityViolation)
        self.assertIsNone(await self._get_object("beta.example", forged["object_id"]))

    async def test_relay_from_a_non_peer_origin_fetches_its_key(self):
        """beta holds no key for the origin: it fetches the origin's key from
        the origin and verifies the relayed object."""
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            peer = await fed.get_peer(s, "gamma.example")
            peer.public_key = None
            s.add(peer)
            await s.commit()
        env = await self._sign_envelope_as("gamma.example", actor="@gina@gamma.example")
        priv, kid = await self._alpha_key()
        result = await self._process_at_beta(_relay(env, "alpha.example", priv, kid))
        self.assertEqual(result["status"], "accepted", result)

    async def test_blocked_origin_key_is_not_used(self):
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            await fed.set_peer_status(s, "gamma.example", FederatedPeerStatus.BLOCKED)
        env = await self._sign_envelope_as("gamma.example", actor="@gina@gamma.example")
        priv, kid = await self._alpha_key()
        with self.assertRaises(FederationError):
            await self._process_at_beta(_relay(env, "alpha.example", priv, kid))


class TestResolveOriginKey(_RoutingDBTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        fed.reset_origin_key_cache()
        self.fetched = []
        self._doc = None

        async def fetch(url):
            self.fetched.append(url)
            return self._doc

        fed.set_key_fetch_transport(fetch)

    async def asyncTearDown(self):
        fed.set_key_fetch_transport(None)
        fed.reset_origin_key_cache()
        await super().asyncTearDown()

    async def test_fetched_key_must_match_its_fingerprint(self):
        _priv, pub, kid = _key("far.example")
        _other_priv, other_pub, _other_kid = _key("far.example")
        self._doc = {"key_id": kid, "alg": "ed25519", "public_key": other_pub}
        async with get_session(self._db_engine) as s:
            self.assertIsNone(await fed.resolve_origin_key(s, kid))
        fed.reset_origin_key_cache()
        self._doc = {"key_id": kid, "alg": "ed25519", "public_key": pub}
        async with get_session(self._db_engine) as s:
            self.assertEqual(await fed.resolve_origin_key(s, kid), pub)
            # Cached: no second fetch.
            self.assertEqual(await fed.resolve_origin_key(s, kid), pub)
        self.assertEqual(
            self.fetched[-1],
            "https://far.example/federation/keys/" + kid.rsplit("/", 1)[-1],
        )
        self.assertEqual(len(self.fetched), 2)

    async def test_malformed_key_id_is_refused(self):
        async with get_session(self._db_engine) as s:
            for bad in (
                "far.example",
                "far.example/keys/",
                "far.example/x/abc",
                "user@far.example/keys/0123456789abcdef",
                "far.example:8443/keys/0123456789abcdef",
                "far.example/keys/0123456789abcdef?x=1",
                "localhost/keys/0123456789abcdef",
            ):
                self.assertIsNone(await fed.resolve_origin_key(s, bad), bad)
        self.assertEqual(self.fetched, [])


class TestRouteEntitlement(_RoutingDBTest):
    async def test_third_party_cannot_advertise_a_direct_peer(self):
        await self._peer("dest.example", base_trust=Decimal("0.5"))
        await self._peer("other.example", base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="other.example",
                dest_domain="dest.example",
                as_path=["other.example", "dest.example"],
            )
            self.assertIsNone(route)
            hops = await fed_routing.ranked_next_hops(session, "dest.example")
            self.assertEqual([p.domain for p in hops], ["dest.example"])

    async def test_destination_may_advertise_itself(self):
        await self._peer("dest.example")
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="dest.example",
                dest_domain="dest.example",
                as_path=["dest.example"],
            )
            self.assertIsNotNone(route)

    async def test_learned_route_does_not_outrank_a_direct_peer(self):
        """A third-party route already in the RIB (learned before) is not
        used while the destination is an eligible direct peer."""
        await self._peer("dest.example", base_trust=Decimal("0.5"))
        await self._peer("other.example", base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            session.add(
                FederationRoute(
                    dest_domain="dest.example",
                    next_hop="other.example",
                    learned_from="other.example",
                    as_path='["other.example", "dest.example"]',
                    origin_domain="dest.example",
                    path_length=2,
                    local_pref=Decimal("0.9"),
                    is_best=True,
                    withdrawn=False,
                )
            )
            await session.commit()
            hops = await fed_routing.ranked_next_hops(session, "dest.example")
            self.assertEqual([p.domain for p in hops], ["dest.example"])

    async def test_non_peer_destination_still_learned_via_transit(self):
        await self._peer("other.example")
        async with get_session(self._db_engine) as session:
            route = await fed_routing.import_advertisement(
                session,
                from_peer_domain="other.example",
                dest_domain="far.example",
                as_path=["other.example", "far.example"],
            )
            self.assertIsNotNone(route)
