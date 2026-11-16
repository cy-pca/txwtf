"""Cross-domain encrypted-media grants — Encrypted Media Store M4.

Boots two complete tx.wtf domains in-process (reusing the Phase 12 multi-domain
harness) and exercises the federated encrypted-media surface over the real
signed server-to-server transport:

  * **Grant relay** — alice@alpha grants @bob@beta access to an encrypted media
    object; alpha relays a signed ``EncryptedMediaGrant`` envelope to beta, which
    stores an inbound grant for bob and raises a ``FEDERATED_MEDIA_GRANT``
    notification. beta stores only the opaque ``wrapped_cek`` — never the CEK,
    the plaintext, or the ciphertext blob.
  * **Ciphertext pull** — bob's home domain (beta) lazily pulls the ciphertext
    from the origin (alpha) with a signed S2S GET; the origin authorizes the
    request against the real ``MediaKeyGrant`` for beta's domain and returns the
    exact ciphertext byte-for-byte (the relay never decrypts).
  * **Authorization** — the origin refuses a blob pull for a wrong grantee /
    wrong CEK version.

Run CI-style with file-backed SQLite (each domain uses its own dedicated file):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/medfed.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/medfed.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_media_federation.py
"""

import base64
import os
from urllib.parse import urlparse

from sqlmodel import func, select

from txwtf.core import federation as fed
from txwtf.core import media_federation, media_store
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import MediaStoreError
from txwtf.core.model import (
    FederatedMediaGrant,
    Notification,
    NotificationType,
    UserFile,
)
from txwtf.core.storage import get_storage_backend

from tests.test_federation_multidomain import _MultiDomainTest, _safe_json


def _b64(nbytes: int) -> str:
    return base64.b64encode(os.urandom(nbytes)).decode("ascii")


class TestMediaFederation(_MultiDomainTest):
    DOMAINS = ["alpha.example", "beta.example"]

    # -- transports (in-process ASGI routing) ------------------------------

    async def _grant_deliver(self, url, envelope, headers):
        """DeliverFn for send_remote_media_grant: repost the *canonical* bytes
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

    async def _blob_fetch(self, url, headers):
        """FetchBytesFn for fetch_remote_ciphertext: route the signed GET
        (query string preserved) to the origin's in-process ASGI client."""
        parsed = urlparse(url)
        client = self.domains[parsed.hostname].client
        full = parsed.path + (("?" + parsed.query) if parsed.query else "")
        resp = await client.get(full, headers=headers)
        resp.raise_for_status()
        return resp.content

    # -- helpers -----------------------------------------------------------

    async def _create_media(self, name, owner_id, ciphertext, self_wrap):
        d = self.domains[name]
        storage = get_storage_backend()
        async with get_session(d.engine) as s:
            obj = await media_store.create_encrypted_object(
                s,
                owner_user_id=owner_id,
                storage=storage,
                ciphertext=ciphertext,
                original_name="secret.png",
                checksum_sha256="0" * 64,
                encryption_algorithm="xchacha20poly1305",
                encryption_nonce=_b64(24),
                self_wrapped_cek=self_wrap,
                grantee_identity_key_id="alice-key-1",
            )
            return obj.id

    async def _add_federated_grant(self, name, obj_id, owner_id, grantee, wrap):
        d = self.domains[name]
        async with get_session(d.engine) as s:
            created = await media_store.add_grants(
                s,
                media_object_id=obj_id,
                owner_user_id=owner_id,
                grants=[
                    {
                        "grantee": grantee,
                        "grantee_domain": grantee.lstrip("@").split("@", 1)[1],
                        "grantee_identity_key_id": "bob-key-1",
                        "wrapped_cek": wrap,
                    }
                ],
            )
            await s.commit()
            return created[0].wrapped_cek

    async def _count_inbound(self, name, user_id):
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

    # -- tests -------------------------------------------------------------

    async def test_grant_relay_and_ciphertext_pull(self):
        """alice@alpha shares encrypted media with @bob@beta; beta pulls it."""
        alice = await self._mk_user("alpha.example", "alice")
        bob = await self._mk_user("beta.example", "bob")

        plaintext_ct = os.urandom(4096)  # opaque ciphertext bytes
        alice_wrap = _b64(48)
        bob_wrap = _b64(48)

        obj_id = await self._create_media(
            "alpha.example", alice, plaintext_ct, alice_wrap
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        self.assertEqual(grantee, "@bob@beta.example")

        # Owner stores the local federated grant, then relays it to beta.
        stored_wrap = await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, bob_wrap
        )
        self.assertEqual(stored_wrap, bob_wrap)

        a = self.domains["alpha.example"]
        async with get_session(a.engine) as s:
            out = await media_federation.send_remote_media_grant(
                s,
                media_object_id=obj_id,
                owner_user_id=alice,
                grantee_actor=grantee,
                wrapped_cek=bob_wrap,
                grantee_identity_key_id="bob-key-1",
                deliver=self._grant_deliver,
            )
        self.assertEqual(out.direction, "out")

        # beta received exactly one inbound grant for bob + a notification.
        self.assertEqual(await self._count_inbound("beta.example", bob), 1)
        b = self.domains["beta.example"]
        async with get_session(b.engine) as s:
            rows = await media_federation.list_remote_media_grants(s, bob)
            self.assertEqual(len(rows), 1)
            grant = rows[0]
            # beta holds only the opaque wrap — never the CEK or plaintext.
            self.assertEqual(grant.wrapped_cek, bob_wrap)
            self.assertEqual(grant.origin_domain, "alpha.example")
            self.assertEqual(grant.media_object_id, obj_id)
            self.assertEqual(grant.owner, "@alice@alpha.example")

            notif = (
                await s.exec(
                    select(Notification).where(
                        Notification.user_id == bob,
                        Notification.notification_type
                        == NotificationType.FEDERATED_MEDIA_GRANT,
                    )
                )
            ).first()
            self.assertIsNotNone(notif)

            # beta never stored the ciphertext blob locally.
            n_files = (await s.exec(select(func.count()).select_from(UserFile))).one()
            self.assertEqual(int(n_files), 0)

            # beta lazily pulls the ciphertext from alpha; bytes match exactly.
            data = await media_federation.fetch_remote_ciphertext(
                s, grant, fetch=self._blob_fetch
            )
        self.assertEqual(data, plaintext_ct)

    async def test_origin_blob_authorization(self):
        """serve_ciphertext (origin-side) enforces grantee, domain & version."""
        alice = await self._mk_user("alpha.example", "alice")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(1024), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        storage = get_storage_backend()
        async with get_session(a.engine) as s:
            # The real grantee from the right domain is authorized.
            data = await media_federation.serve_ciphertext(
                s,
                storage,
                media_object_id=obj_id,
                cek_version=1,
                requester_domain="beta.example",
                grantee_actor=grantee,
            )
            self.assertEqual(len(data), 1024)

            # Unknown grantee → access denied.
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.serve_ciphertext(
                    s,
                    storage,
                    media_object_id=obj_id,
                    cek_version=1,
                    requester_domain="beta.example",
                    grantee_actor="@mallory@beta.example",
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaAccessDenied)

            # Right grantee but wrong requesting domain → access denied.
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.serve_ciphertext(
                    s,
                    storage,
                    media_object_id=obj_id,
                    cek_version=1,
                    requester_domain="evil.example",
                    grantee_actor=grantee,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaAccessDenied)

            # A CEK version with no grant → access denied (grants are
            # version-scoped, so a stale/unknown version has no authorization).
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.serve_ciphertext(
                    s,
                    storage,
                    media_object_id=obj_id,
                    cek_version=99,
                    requester_domain="beta.example",
                    grantee_actor=grantee,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaAccessDenied)

    async def test_origin_blob_version_conflict_after_rotation(self):
        """serve_ciphertext raises MediaVersionConflict when a grant exists for
        the requested version but the object's CEK has since rotated."""
        alice = await self._mk_user("alpha.example", "alice")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(1024), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        storage = get_storage_backend()
        # Simulate a CEK rotation on the object *without* re-issuing the
        # version-1 grant: the grant row still authorizes version 1, but the
        # object now advertises version 2, so the old blob is gone.
        async with get_session(a.engine) as s:
            obj = await media_store.get_object(s, obj_id)
            obj.cek_version = 2
            s.add(obj)
            await s.commit()

        async with get_session(a.engine) as s:
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.serve_ciphertext(
                    s,
                    storage,
                    media_object_id=obj_id,
                    cek_version=1,
                    requester_domain="beta.example",
                    grantee_actor=grantee,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaVersionConflict)

    async def test_fetch_remote_ciphertext_transport_error(self):
        """A transport failure while pulling ciphertext surfaces as
        MediaObjectNotFound rather than leaking the raw exception."""
        alice = await self._mk_user("alpha.example", "alice")
        bob = await self._mk_user("beta.example", "bob")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(512), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        async with get_session(a.engine) as s:
            await media_federation.send_remote_media_grant(
                s,
                media_object_id=obj_id,
                owner_user_id=alice,
                grantee_actor=grantee,
                wrapped_cek=_b64(48),
                deliver=self._grant_deliver,
            )
        b = self.domains["beta.example"]

        async def _boom(url, headers):
            raise RuntimeError("connection reset")

        async with get_session(b.engine) as s:
            grant = (await media_federation.list_remote_media_grants(s, bob))[0]
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.fetch_remote_ciphertext(s, grant, fetch=_boom)
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaObjectNotFound)

    async def test_fetch_remote_ciphertext_malformed_response(self):
        """A non-bytes ciphertext response is rejected as MediaObjectNotFound."""
        alice = await self._mk_user("alpha.example", "alice")
        bob = await self._mk_user("beta.example", "bob")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(512), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        async with get_session(a.engine) as s:
            await media_federation.send_remote_media_grant(
                s,
                media_object_id=obj_id,
                owner_user_id=alice,
                grantee_actor=grantee,
                wrapped_cek=_b64(48),
                deliver=self._grant_deliver,
            )
        b = self.domains["beta.example"]

        async def _garbage(url, headers):
            return "not-bytes"

        async with get_session(b.engine) as s:
            grant = (await media_federation.list_remote_media_grants(s, bob))[0]
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.fetch_remote_ciphertext(s, grant, fetch=_garbage)
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaObjectNotFound)

    async def test_inbound_grant_idempotent(self):
        """Re-delivering the same grant envelope does not duplicate."""
        alice = await self._mk_user("alpha.example", "alice")
        bob = await self._mk_user("beta.example", "bob")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(512), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        for _ in range(2):
            async with get_session(a.engine) as s:
                # Re-send the *same* object_id envelope twice.
                await media_federation.send_remote_media_grant(
                    s,
                    media_object_id=obj_id,
                    owner_user_id=alice,
                    grantee_actor=grantee,
                    wrapped_cek=_b64(48),
                    deliver=self._grant_deliver,
                )
        # Two distinct object_ids → two inbound rows (each send makes a new id);
        # idempotency is per Object-ID, so assert a *replay* of one id is a no-op.
        b = self.domains["beta.example"]
        async with get_session(b.engine) as s:
            rows = await media_federation.list_remote_media_grants(s, bob)
            first = rows[0]
            envelope = {
                "object_id": first.object_id,
                "origin": "alpha.example",
                "actor": first.owner,
                "payload": {
                    "owner": first.owner,
                    "grantee": first.grantee,
                    "origin_domain": "alpha.example",
                    "media_object_id": first.media_object_id,
                    "cek_version": first.cek_version,
                    "wrapped_cek": first.wrapped_cek,
                },
            }
            before = await self._count_inbound("beta.example", bob)
            dup = await media_federation.receive_remote_media_grant(s, envelope)
            after = await self._count_inbound("beta.example", bob)
            self.assertEqual(dup.object_id, first.object_id)
            self.assertEqual(before, after)
