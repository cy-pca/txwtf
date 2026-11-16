"""Cross-domain E2EE DM federation — Phase E4 (see docs/roadmap/E2EE.md).

Boots two complete tx.wtf domains in-process (reusing the Phase 12 multi-domain
harness) and exercises the federated end-to-end-encryption surface over the real
signed server-to-server transport:

  * **Cross-domain prekey discovery** — alice@alpha fetches bob@beta's X3DH
    prekey bundle from beta's home domain, consuming one one-time prekey there;
    the bundle is public key material only.
  * **Encrypted-DM relay** — alice@alpha relays an opaque ciphertext + wrapped
    key + ratchet header to beta; beta stores it for bob and raises a local
    ``FEDERATED_DIRECT_MESSAGE`` notification, and the stored ciphertext matches
    byte-for-byte (the relay never decrypts).
  * **Idempotent inbound** — re-delivering the same envelope does not duplicate.
  * **Trust / peering enforcement** — an unknown recipient domain is rejected,
    and a signed request from a non-peer is refused by the S2S endpoint.

Run CI-style with file-backed SQLite (each domain uses its own dedicated file):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2eefed.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2eefed.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_federation.py
"""

import base64
import os

from sqlmodel import func, select

from txwtf.core import e2ee_federation, e2ee_keys
from txwtf.core import federation as fed
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import E2EEError, FederationError
from txwtf.core.model import (
    FederatedEncryptedMessage,
    Notification,
    NotificationType,
    UserOneTimePreKey,
)

from tests.test_federation_multidomain import _MultiDomainTest, _safe_json


def _b64(nbytes: int) -> str:
    return base64.b64encode(os.urandom(nbytes)).decode("ascii")


class TestE2EEFederation(_MultiDomainTest):
    DOMAINS = ["alpha.example", "beta.example"]

    # -- helpers -----------------------------------------------------------

    async def _publish_keys(self, name, user_id, *, opk_count=2):
        """Publish a user's X3DH public bundle on domain ``name``."""
        d = self.domains[name]
        async with get_session(d.engine) as s:
            await e2ee_keys.publish_identity(
                s,
                user_id,
                identity_key_ed25519=_b64(32),
                identity_key_x25519=_b64(32),
                registration_id=4242,
                signed_prekey={
                    "key_id": 1,
                    "public_key": _b64(32),
                    "signature": _b64(64),
                },
                one_time_prekeys=[
                    {"key_id": i + 1, "public_key": _b64(32)} for i in range(opk_count)
                ],
            )

    async def _fetch_deliver(self, url, headers):
        """FetchFn for fetch_remote_prekey_bundle: route the signed GET to the
        target domain's in-process ASGI client."""
        client, path = self._route(url)
        resp = await client.get(path, headers=headers)
        resp.raise_for_status()
        return resp.json()

    async def _dm_deliver(self, url, envelope, headers):
        """DeliverFn for send_remote_encrypted_dm: repost the *canonical* bytes
        the sender hashed so the detached body signature verifies."""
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

    async def _count_opks(self, name, user_id):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            n = (
                await s.exec(
                    select(func.count())
                    .select_from(UserOneTimePreKey)
                    .where(
                        UserOneTimePreKey.user_id == user_id,
                        UserOneTimePreKey.consumed == False,  # noqa: E712
                    )
                )
            ).one()
        return int(n)

    # -- tests -------------------------------------------------------------

    async def test_cross_domain_prekey_discovery(self):
        """alice@alpha fetches bob@beta's bundle; an OPK is consumed on beta."""
        bob = await self._mk_user("beta.example", "bob")
        await self._publish_keys("beta.example", bob, opk_count=2)
        self.assertEqual(await self._count_opks("beta.example", bob), 2)

        alpha = self.domains["alpha.example"]
        async with get_session(alpha.engine) as s:
            bundle = await e2ee_federation.fetch_remote_prekey_bundle(
                s, "bob@beta.example", fetch=self._fetch_deliver
            )

        self.assertEqual(bundle["address"], "bob@beta.example")
        self.assertEqual(bundle["username"], "bob")
        self.assertTrue(bundle["identity_key_x25519"])
        self.assertIn("signed_prekey", bundle)
        self.assertTrue(bundle["signed_prekey"]["public_key"])
        self.assertIsNotNone(bundle["one_time_prekey"])
        # The remote domain consumed exactly one one-time prekey.
        self.assertEqual(await self._count_opks("beta.example", bob), 1)

    async def test_prekey_discovery_local_address_rejected(self):
        """Fetching a *local* address via the federated path is rejected."""
        alice = await self._mk_user("alpha.example", "alice")
        await self._publish_keys("alpha.example", alice)
        a = self.domains["alpha.example"]
        with self.assertRaises(E2EEError) as ctx:
            async with get_session(a.engine) as s:
                await e2ee_federation.fetch_remote_prekey_bundle(
                    s, "alice@alpha.example", fetch=self._fetch_deliver
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.E2EERemoteRecipientRequired)

    async def test_prekey_discovery_unknown_peer_rejected(self):
        """A recipient domain that is not a peer is refused."""
        a = self.domains["alpha.example"]
        with self.assertRaises(FederationError) as ctx:
            async with get_session(a.engine) as s:
                await e2ee_federation.fetch_remote_prekey_bundle(
                    s, "nobody@stranger.invalid", fetch=self._fetch_deliver
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationPeerNotFound)

    async def test_encrypted_dm_relay_end_to_end(self):
        """alice@alpha relays an opaque DM to bob@beta; beta stores + notifies."""
        alice = await self._mk_user("alpha.example", "alice")
        bob = await self._mk_user("beta.example", "bob")
        await self._publish_keys("beta.example", bob)

        ciphertext = _b64(96)
        wrapped_key = _b64(48)
        header = _b64(40)

        a = self.domains["alpha.example"]
        async with get_session(a.engine) as s:
            out = await e2ee_federation.send_remote_encrypted_dm(
                s,
                from_user_id=alice,
                to_actor="bob@beta.example",
                ciphertext=ciphertext,
                wrapped_key=wrapped_key,
                header=header,
                conversation_ref="conv-xyz",
                deliver=self._dm_deliver,
            )
        object_id = out.object_id
        self.assertEqual(out.direction, "out")
        self.assertEqual(out.recipient, "bob@beta.example")

        # The recipient domain stored an inbound row with the *same* opaque bytes.
        b = self.domains["beta.example"]
        async with get_session(b.engine) as s:
            inbound = (
                await s.exec(
                    select(FederatedEncryptedMessage).where(
                        FederatedEncryptedMessage.object_id == object_id
                    )
                )
            ).first()
            self.assertIsNotNone(inbound)
            self.assertEqual(inbound.direction, "in")
            self.assertEqual(inbound.local_user_id, bob)
            self.assertEqual(inbound.sender, "alice@alpha.example")
            self.assertEqual(inbound.ciphertext, ciphertext)
            self.assertEqual(inbound.wrapped_key, wrapped_key)
            self.assertEqual(inbound.header, header)
            self.assertEqual(inbound.conversation_ref, "conv-xyz")

            # A federated-DM notification was raised for bob.
            notif = (
                await s.exec(
                    select(Notification).where(
                        Notification.user_id == bob,
                        Notification.notification_type
                        == NotificationType.FEDERATED_DIRECT_MESSAGE,
                    )
                )
            ).first()
            self.assertIsNotNone(notif)

            # bob lists his inbound federated encrypted DMs.
            listed = await e2ee_federation.list_remote_encrypted_dms(
                s, bob, direction="in"
            )
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["ciphertext"], ciphertext)
            self.assertEqual(listed[0]["wrapped_key"], wrapped_key)

    async def test_encrypted_dm_relay_idempotent(self):
        """Re-delivering the *same* signed envelope does not duplicate."""
        await self._mk_user("alpha.example", "alice")
        bob = await self._mk_user("beta.example", "bob")

        payload = {
            "sender": "alice@alpha.example",
            "recipient": "bob@beta.example",
            "ciphertext": _b64(64),
            "wrapped_key": _b64(48),
            "header": _b64(40),
            "algorithm": "dr-v1",
            "conversation_ref": None,
        }
        # Build + sign the envelope ONCE, then POST the identical bytes twice.
        frm = self.domains["alpha.example"]
        async with get_session(frm.engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
        key_id = fed.build_key_id("alpha.example", pub)
        oid = fed.make_object_id("alpha.example", e2ee_federation.E2EE_DM_OBJ_TYPE)
        env = fed.build_envelope(
            object_id=oid,
            origin="alpha.example",
            activity=e2ee_federation.E2EE_DM_ACTIVITY,
            obj_type=e2ee_federation.E2EE_DM_OBJ_TYPE,
            actor=payload["sender"],
            audience=[payload["recipient"]],
            payload=payload,
        )
        signed = fed.sign_envelope(env, priv, key_id)
        raw = fed._canonical_bytes(signed)
        headers = fed.sign_request(
            "POST",
            "/federation/e2ee/dm",
            priv,
            key_id,
            body_sha256=fed.body_sha256_hex(raw),
        )
        headers["content-type"] = "application/json"
        beta = self.domains["beta.example"]
        resp1 = await beta.client.post(
            "/federation/e2ee/dm", content=raw, headers=headers
        )
        resp2 = await beta.client.post(
            "/federation/e2ee/dm", content=raw, headers=headers
        )
        self.assertEqual(resp1.status_code, 200, _safe_json(resp1))
        self.assertEqual(resp2.status_code, 200, _safe_json(resp2))

        async with get_session(beta.engine) as s:
            n = (
                await s.exec(
                    select(func.count())
                    .select_from(FederatedEncryptedMessage)
                    .where(FederatedEncryptedMessage.object_id == oid)
                )
            ).one()
            self.assertEqual(int(n), 1)
            listed = await e2ee_federation.list_remote_encrypted_dms(
                s, bob, direction="in"
            )
            self.assertEqual(len(listed), 1)

    async def test_encrypted_dm_local_recipient_rejected(self):
        """Relaying to a *local* recipient via the federated path is rejected."""
        alice = await self._mk_user("alpha.example", "alice")
        await self._mk_user("alpha.example", "carol")
        a = self.domains["alpha.example"]
        with self.assertRaises(E2EEError) as ctx:
            async with get_session(a.engine) as s:
                await e2ee_federation.send_remote_encrypted_dm(
                    s,
                    from_user_id=alice,
                    to_actor="carol@alpha.example",
                    ciphertext=_b64(64),
                    wrapped_key=_b64(48),
                    deliver=self._dm_deliver,
                )
        self.assertEqual(ctx.exception.args[0], ErrorCode.E2EERemoteRecipientRequired)


class TestE2EEDMTransitRelay(_MultiDomainTest):
    """Multi-hop transit of opaque encrypted DMs (see docs/roadmap/FEDERATION.md).

    Boots a three-domain mesh (alpha, beta, gamma) and drives
    :func:`e2ee_federation.relay_or_receive_encrypted_dm` on the *middle* node
    (beta) for a DM addressed to a user whose home is a *different* domain
    (gamma). Exercises the transit branches the two-domain suite never reaches:
    forward-to-home, loop detection, TTL exhaustion, and dedup on re-delivery.
    """

    DOMAINS = ["alpha.example", "beta.example", "gamma.example"]

    async def _relay_deliver(self, url, envelope, headers):
        """DeliverFn: repost the transit node's re-signed canonical bytes to
        the next-hop domain's in-process ASGI endpoint."""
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

    def _dm_envelope(self, *, sender, recipient, ttl=6, path=None):
        """Build an unsigned encrypted-DM envelope destined for ``recipient``."""
        payload = {
            "sender": sender,
            "recipient": recipient,
            "ciphertext": _b64(64),
            "wrapped_key": _b64(48),
            "header": _b64(40),
            "algorithm": "dr-v1",
            "conversation_ref": None,
        }
        _, origin = sender.split("@", 1)
        oid = fed.make_object_id(origin, e2ee_federation.E2EE_DM_OBJ_TYPE)
        env = fed.build_envelope(
            object_id=oid,
            origin=origin,
            activity=e2ee_federation.E2EE_DM_ACTIVITY,
            obj_type=e2ee_federation.E2EE_DM_OBJ_TYPE,
            actor=sender,
            audience=[recipient],
            payload=payload,
            ttl=ttl,
        )
        if path is not None:
            env["path"] = list(path)
        return env

    async def _signed_by_origin(self, env):
        """Sign ``env`` as its origin does, which also attaches the origin
        signature a transit receiver verifies."""
        d = self.domains[env["origin"]]
        async with get_session(d.engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
        return fed.sign_envelope(env, priv, fed.build_key_id(env["origin"], pub))

    async def _count_inbound(self, name, object_id):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            n = (
                await s.exec(
                    select(func.count())
                    .select_from(FederatedEncryptedMessage)
                    .where(FederatedEncryptedMessage.object_id == object_id)
                )
            ).one()
        return int(n)

    async def test_transit_relay_forwards_to_home(self):
        """beta transits an opaque DM for carol@gamma; gamma stores + notifies."""
        carol = await self._mk_user("gamma.example", "carol")
        env = await self._signed_by_origin(
            self._dm_envelope(
                sender="alice@alpha.example", recipient="carol@gamma.example"
            )
        )
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            result = await e2ee_federation.relay_or_receive_encrypted_dm(
                s, env, deliver=self._relay_deliver
            )
        self.assertEqual(result["status"], "relayed", result)
        self.assertIn("gamma.example", result["relayed_to"])
        # gamma (the home) stored exactly one inbound message for carol; beta
        # (the transit node) stored none (it never decrypts or persists bodies).
        self.assertEqual(
            await self._count_inbound("gamma.example", env["object_id"]), 1
        )
        self.assertEqual(await self._count_inbound("beta.example", env["object_id"]), 0)
        gamma = self.domains["gamma.example"]
        async with get_session(gamma.engine) as s:
            listed = await e2ee_federation.list_remote_encrypted_dms(
                s, carol, direction="in"
            )
        self.assertEqual(len(listed), 1)

    async def test_transit_relay_loop_detected(self):
        """A DM whose path already contains the transit node is not forwarded."""
        await self._mk_user("gamma.example", "carol")
        env = self._dm_envelope(
            sender="alice@alpha.example",
            recipient="carol@gamma.example",
            path=["alpha.example", "beta.example"],
        )
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            result = await e2ee_federation.relay_or_receive_encrypted_dm(
                s, env, deliver=self._relay_deliver
            )
        self.assertEqual(result["status"], "loop", result)
        self.assertEqual(result["relayed_to"], [])
        self.assertEqual(
            await self._count_inbound("gamma.example", env["object_id"]), 0
        )

    async def test_transit_relay_ttl_exhausted(self):
        """A DM with no hop budget left is dropped rather than forwarded."""
        await self._mk_user("gamma.example", "carol")
        env = self._dm_envelope(
            sender="alice@alpha.example", recipient="carol@gamma.example", ttl=0
        )
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            result = await e2ee_federation.relay_or_receive_encrypted_dm(
                s, env, deliver=self._relay_deliver
            )
        self.assertEqual(result["status"], "ttl_exhausted", result)
        self.assertEqual(result["relayed_to"], [])
        self.assertEqual(
            await self._count_inbound("gamma.example", env["object_id"]), 0
        )

    async def test_transit_relay_duplicate_not_reforwarded(self):
        """Re-transiting the same Object-ID dedups instead of double-forwarding."""
        carol = await self._mk_user("gamma.example", "carol")
        env = await self._signed_by_origin(
            self._dm_envelope(
                sender="alice@alpha.example", recipient="carol@gamma.example"
            )
        )
        beta = self.domains["beta.example"]
        async with get_session(beta.engine) as s:
            first = await e2ee_federation.relay_or_receive_encrypted_dm(
                s, env, deliver=self._relay_deliver
            )
        self.assertEqual(first["status"], "relayed", first)
        async with get_session(beta.engine) as s:
            second = await e2ee_federation.relay_or_receive_encrypted_dm(
                s, env, deliver=self._relay_deliver
            )
        self.assertEqual(second["status"], "duplicate", second)
        self.assertEqual(second["relayed_to"], [])
        # The home domain still holds exactly one copy despite the re-transit.
        self.assertEqual(
            await self._count_inbound("gamma.example", env["object_id"]), 1
        )
        async with get_session(self.domains["gamma.example"].engine) as s:
            listed = await e2ee_federation.list_remote_encrypted_dms(
                s, carol, direction="in"
            )
        self.assertEqual(len(listed), 1)
