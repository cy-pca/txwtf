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
  * **Streaming and ranges** (cy-pca/txwtf#44) — both hops stream; HEAD, and
    one byte range (206/416), work on the origin's S2S endpoint and through
    the grantee's ``/media/encrypted/federated/{grant_id}/blob``, which
    forwards Range and If-Range on its signed request. A fake origin shows the
    grantee's side passing bytes on before the origin has sent them all.

Run CI-style with file-backed SQLite (each domain uses its own dedicated file):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/medfed.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/medfed.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_media_federation.py
"""

import asyncio
import base64
import os
import uuid
from unittest import mock
from urllib.parse import parse_qs

import httpx
from sqlmodel import func, select

from txwtf.core import federation as fed
from txwtf.core import gen_user, media_federation, media_store, register_user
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


class _MeshBlobTransport(httpx.AsyncBaseTransport):
    """The blob pull's transport over the in-process mesh: each request goes
    to the ASGI app of the domain its URL names."""

    def __init__(self, domains):
        self._domains = domains

    async def handle_async_request(self, request):
        app = self._domains[request.url.host].app
        return await httpx.ASGITransport(app=app).handle_async_request(request)


class _GatedStream(httpx.AsyncByteStream):
    """A fake origin's body: the first chunk at once, the rest only after
    ``gate`` is set, so a pull that reads everything before answering hangs."""

    def __init__(self, chunks, gate):
        self.chunks = chunks
        self.gate = gate
        self.closed = False

    async def __aiter__(self):
        for i, chunk in enumerate(self.chunks):
            if i == 1:
                await asyncio.wait_for(self.gate.wait(), 10)
            yield chunk

    async def aclose(self):
        self.closed = True


async def _asgi_call(app, method, path, headers, on_body=None):
    """Call ``app`` directly, recording each ASGI message it sends; ``on_body``
    sees every body message as it is sent. Returns (status, headers, bodies)."""
    raw = [(b"host", b"beta.example")]
    raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": raw,
        "client": ("127.0.0.1", 50000),
        "server": ("beta.example", 80),
    }
    done = asyncio.Event()
    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and on_body is not None:
            on_body(message)

    await app(scope, receive, send)
    done.set()
    start = next(m for m in sent if m["type"] == "http.response.start")
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    return start["status"], dict(start["headers"]), bodies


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

    def _blob_transport(self, transport):
        """Pull ciphertext over ``transport`` for the rest of the test."""
        media_federation.set_blob_transport(transport)
        self.addCleanup(media_federation.set_blob_transport, None)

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
            self._blob_transport(_MeshBlobTransport(self.domains))
            remote = await media_federation.open_remote_ciphertext(s, grant)
            self.assertEqual(remote.status_code, 200)
            data = b"".join([chunk async for chunk in remote.aiter_bytes()])
        self.assertEqual(data, plaintext_ct)

    async def test_origin_blob_authorization(self):
        """authorize_ciphertext_pull (origin-side) enforces grantee, domain &
        version."""
        alice = await self._mk_user("alpha.example", "alice")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(1024), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        async with get_session(a.engine) as s:
            # The real grantee from the right domain is authorized.
            obj = await media_federation.authorize_ciphertext_pull(
                s,
                media_object_id=obj_id,
                cek_version=1,
                requester_domain="beta.example",
                grantee_actor=grantee,
            )
            self.assertEqual(obj.id, obj_id)

            # Unknown grantee → access denied.
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.authorize_ciphertext_pull(
                    s,
                    media_object_id=obj_id,
                    cek_version=1,
                    requester_domain="beta.example",
                    grantee_actor="@mallory@beta.example",
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaAccessDenied)

            # Right grantee but wrong requesting domain → access denied.
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.authorize_ciphertext_pull(
                    s,
                    media_object_id=obj_id,
                    cek_version=1,
                    requester_domain="evil.example",
                    grantee_actor=grantee,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaAccessDenied)

            # A CEK version with no grant → access denied (grants are
            # version-scoped, so a stale/unknown version has no authorization).
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.authorize_ciphertext_pull(
                    s,
                    media_object_id=obj_id,
                    cek_version=99,
                    requester_domain="beta.example",
                    grantee_actor=grantee,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaAccessDenied)

    async def test_origin_blob_version_conflict_after_rotation(self):
        """authorize_ciphertext_pull raises MediaVersionConflict when a grant
        exists for the requested version but the object's CEK has since
        rotated."""
        alice = await self._mk_user("alpha.example", "alice")
        obj_id = await self._create_media(
            "alpha.example", alice, os.urandom(1024), _b64(48)
        )
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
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
                await media_federation.authorize_ciphertext_pull(
                    s,
                    media_object_id=obj_id,
                    cek_version=1,
                    requester_domain="beta.example",
                    grantee_actor=grantee,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaVersionConflict)

    async def test_open_remote_ciphertext_transport_error(self):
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

        def _boom(request):
            raise httpx.ConnectError("connection reset", request=request)

        self._blob_transport(httpx.MockTransport(_boom))
        async with get_session(b.engine) as s:
            grant = (await media_federation.list_remote_media_grants(s, bob))[0]
            with self.assertRaises(MediaStoreError) as ctx:
                await media_federation.open_remote_ciphertext(s, grant)
            self.assertEqual(ctx.exception.args[0], ErrorCode.MediaObjectNotFound)

    async def test_open_remote_ciphertext_unusable_answers(self):
        """An origin error, or a 206 or 416 that doesn't fit the request, is
        MediaObjectNotFound, and the origin's response is released."""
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

        answers = [
            # (status, headers, the Range the grantee sent)
            (403, {}, None),
            (404, {}, "bytes=0-9"),
            (409, {}, None),
            (302, {"location": "http://elsewhere.example/blob"}, None),
            (204, {}, None),
            (206, {"content-range": "bytes 0-9/512"}, None),  # no Range sent
            (206, {}, "bytes=0-9"),  # no Content-Range
            (416, {"content-range": "bytes */512"}, None),  # no Range sent
            (200, {"content-encoding": "gzip"}, None),  # not the stored bytes
        ]
        streams = []

        def _answer(request):
            status, headers, _ = answers[len(streams)]
            stream = _GatedStream([b"x" * 10], asyncio.Event())
            streams.append(stream)
            return httpx.Response(status, headers=headers, stream=stream)

        self._blob_transport(httpx.MockTransport(_answer))
        async with get_session(b.engine) as s:
            grant = (await media_federation.list_remote_media_grants(s, bob))[0]
            for status, headers, range_header in answers:
                with self.assertRaises(MediaStoreError, msg=status) as ctx:
                    await media_federation.open_remote_ciphertext(
                        s, grant, range_header=range_header
                    )
                self.assertEqual(
                    ctx.exception.args[0], ErrorCode.MediaObjectNotFound, status
                )
        self.assertEqual(len(streams), len(answers))
        self.assertTrue(all(stream.closed for stream in streams))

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

    # -- streaming and ranges (cy-pca/txwtf#44) ----------------------------

    async def _signed_in(self, name, username=None):
        """A user in ``name``'s default group, signed in: (id, auth headers)."""
        d = self.domains[name]
        fake = gen_user()
        username = username or f"u_{uuid.uuid4().hex[:12]}"
        async with get_session(d.engine) as s:
            user = await register_user(
                s,
                username,
                fake.password,
                fake.password,
                fake.name,
                f"{uuid.uuid4().hex[:8]}_{fake.email}",
                add_user_to_default_group=True,
            )
            user_id = user.id
        resp = await d.client.post(
            "/user/login", json={"username": username, "password": fake.password}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user_id, {"Authorization": f"Bearer {resp.json()['token']}"}

    async def _shared_with_bob(self, ciphertext):
        """alice@alpha's media, granted to a signed-in bob on beta and relayed
        there: (object id, grantee, bob's inbound grant, bob's auth headers)."""
        alice = await self._mk_user("alpha.example", "alice")
        username = f"bob_{uuid.uuid4().hex[:8]}"
        bob, bob_auth = await self._signed_in("beta.example", username)
        obj_id = await self._create_media("alpha.example", alice, ciphertext, _b64(48))
        grantee = media_store.federated_grantee(f"{username}@beta.example")
        wrap = _b64(48)
        await self._add_federated_grant("alpha.example", obj_id, alice, grantee, wrap)
        async with get_session(self.domains["alpha.example"].engine) as s:
            await media_federation.send_remote_media_grant(
                s,
                media_object_id=obj_id,
                owner_user_id=alice,
                grantee_actor=grantee,
                wrapped_cek=wrap,
                grantee_identity_key_id="bob-key-1",
                deliver=self._grant_deliver,
            )
        async with get_session(self.domains["beta.example"].engine) as s:
            grant = (await media_federation.list_remote_media_grants(s, bob))[0]
        return obj_id, grantee, grant, bob_auth

    async def _signed_headers(self, signer, method, path):
        """The S2S signature headers ``signer`` puts on ``method path``."""
        async with get_session(self.domains[signer].engine) as s:
            priv, pub = await fed.get_or_create_signing_key(s)
        return fed.sign_request(method, path, priv, fed.build_key_id(signer, pub))

    async def _rotate_on_alpha(self, obj_id):
        """Bump the object's CEK version without re-issuing its grants."""
        async with get_session(self.domains["alpha.example"].engine) as s:
            obj = await media_store.get_object(s, obj_id)
            obj.cek_version += 1
            s.add(obj)
            await s.commit()

    async def test_origin_blob_endpoint_ranges_head_and_authz(self):
        """``/federation/media/blob/{id}`` streams from storage (the whole
        object is never read), answers one byte range and HEAD, and checks
        the signed peer and the grant first, whatever the method or Range."""
        ct = os.urandom(600_000)  # more than one READ_CHUNK_SIZE piece
        alice = await self._mk_user("alpha.example", "alice")
        obj_id = await self._create_media("alpha.example", alice, ct, _b64(48))
        grantee = media_store.federated_grantee("bob@beta.example")
        await self._add_federated_grant(
            "alpha.example", obj_id, alice, grantee, _b64(48)
        )
        a = self.domains["alpha.example"]
        path = f"/federation/media/blob/{obj_id}"
        query = {"cek_version": "1", "for": grantee}
        size = len(ct)

        async def pull(method="GET", params=query, headers=None, signed_for=None):
            signed = await self._signed_headers(
                "beta.example", signed_for or method, path
            )
            return await a.client.request(
                method, path, params=params, headers={**signed, **(headers or {})}
            )

        backend_cls = type(get_storage_backend())
        whole = AssertionError("read the whole object")
        with mock.patch.object(backend_cls, "retrieve", side_effect=whole):
            r = await pull()
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.content, ct)
            self.assertEqual(r.headers["content-length"], str(size))
            self.assertEqual(r.headers["accept-ranges"], "bytes")
            self.assertEqual(r.headers["x-cek-version"], "1")
            self.assertEqual(
                r.headers["content-disposition"], "attachment; filename=encrypted.bin"
            )
            self.assertNotIn("etag", r.headers)

            r = await pull(headers={"Range": "bytes=100-199"})
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, ct[100:200])
            self.assertEqual(r.headers["content-range"], f"bytes 100-199/{size}")
            self.assertEqual(r.headers["content-length"], "100")
            self.assertEqual(r.headers["x-cek-version"], "1")

            r = await pull(headers={"Range": "bytes=-10"})
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, ct[-10:])

            r = await pull(headers={"Range": "bytes=599990-700000"})
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, ct[599_990:])
            self.assertEqual(
                r.headers["content-range"], f"bytes 599990-{size - 1}/{size}"
            )

            for unsatisfiable in (f"bytes={size}-", "bytes=-0"):
                r = await pull(headers={"Range": unsatisfiable})
                self.assertEqual(r.status_code, 416, unsatisfiable)
                self.assertEqual(r.headers["content-range"], f"bytes */{size}")
                self.assertEqual(r.headers["x-cek-version"], "1")
                self.assertNotIn("content-disposition", r.headers)
                self.assertEqual(r.content, b"")

            # No ETag, so If-Range never holds; several ranges are ignored.
            for headers in (
                {"Range": "bytes=0-9", "If-Range": '"x"'},
                {"Range": "bytes=0-1,5-6"},
                {"Range": "bytes=abc"},
            ):
                r = await pull(headers=headers)
                self.assertEqual(r.status_code, 200, headers)
                self.assertEqual(r.content, ct)

            for headers in (None, {"Range": "bytes=0-9"}):
                r = await pull("HEAD", headers=headers)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers["content-length"], str(size))
                self.assertEqual(r.headers["accept-ranges"], "bytes")
                self.assertEqual(r.headers["x-cek-version"], "1")
                self.assertEqual(r.content, b"")

        # The grant is checked before any Range, for GET and HEAD alike.
        late = {"Range": f"bytes={size}-"}
        for method in ("GET", "HEAD"):
            for params in (
                {**query, "for": "@mallory@beta.example"},
                {**query, "cek_version": "99"},
            ):
                r = await pull(method, params=params, headers=late)
                self.assertEqual(r.status_code, 403, (method, params))
        await self._rotate_on_alpha(obj_id)
        for method in ("GET", "HEAD"):
            r = await pull(method, headers=late)
            self.assertEqual(r.status_code, 409, method)

        # The signed peer comes first of all. Last, because a bad signature
        # lowers beta's trust on alpha.
        for method in ("GET", "HEAD"):
            r = await a.client.request(method, path, params=query, headers=late)
            self.assertEqual(r.status_code, 401, method)
        # A signature covers its method: a GET's doesn't do for a HEAD.
        r = await pull("HEAD", signed_for="GET")
        self.assertEqual(r.status_code, 401)
        r = await pull("GET", signed_for="HEAD")
        self.assertEqual(r.status_code, 401)

    async def test_grantee_blob_endpoint_relays_ranges_and_head(self):
        """``/media/encrypted/federated/{grant_id}/blob`` over the mesh:
        Range and If-Range reach the origin, whose 206, 416 and
        Content-Range come back with the grant's headers; HEAD works; who may
        pull is unchanged."""
        ct = os.urandom(50_000)
        obj_id, _grantee, grant, bob = await self._shared_with_bob(ct)
        self._blob_transport(_MeshBlobTransport(self.domains))
        b = self.domains["beta.example"]
        url = f"/media/encrypted/federated/{grant.id}/blob"
        size = len(ct)

        def assert_grant_headers(r):
            self.assertEqual(r.headers["x-cek-version"], "1")
            self.assertEqual(r.headers["x-encryption-algorithm"], "xchacha20poly1305")
            self.assertEqual(r.headers["x-encryption-nonce"], grant.encryption_nonce)

        r = await b.client.get(url, headers=bob)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.content, ct)
        self.assertEqual(r.headers["content-length"], str(size))
        self.assertEqual(r.headers["accept-ranges"], "bytes")
        self.assertEqual(
            r.headers["content-disposition"], "attachment; filename=encrypted.bin"
        )
        assert_grant_headers(r)

        r = await b.client.get(url, headers={**bob, "Range": "bytes=10-19"})
        self.assertEqual(r.status_code, 206, r.text)
        self.assertEqual(r.content, ct[10:20])
        self.assertEqual(r.headers["content-range"], f"bytes 10-19/{size}")
        self.assertEqual(r.headers["content-length"], "10")
        assert_grant_headers(r)

        r = await b.client.get(url, headers={**bob, "Range": "bytes=-100"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, ct[-100:])
        self.assertEqual(
            r.headers["content-range"], f"bytes {size - 100}-{size - 1}/{size}"
        )

        r = await b.client.get(url, headers={**bob, "Range": f"bytes={size}-"})
        self.assertEqual(r.status_code, 416)
        self.assertEqual(r.headers["content-range"], f"bytes */{size}")
        self.assertNotIn("content-disposition", r.headers)
        self.assertEqual(r.content, b"")
        assert_grant_headers(r)

        for headers in (
            {"Range": "bytes=0-9", "If-Range": '"x"'},
            {"Range": "bytes=0-1,5-6"},
        ):
            r = await b.client.get(url, headers={**bob, **headers})
            self.assertEqual(r.status_code, 200, headers)
            self.assertEqual(r.content, ct)

        r = await b.client.head(url, headers=bob)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-length"], str(size))
        self.assertEqual(r.content, b"")
        assert_grant_headers(r)

        # Only bob may pull bob's grant, with or without a Range.
        _, carol = await self._signed_in("beta.example")
        late = {"Range": f"bytes={size}-"}
        for method in (b.client.get, b.client.head):
            r = await method(url, headers={**carol, **late})
            self.assertEqual(r.status_code, 404)
            r = await method(url, headers=late)
            self.assertIn(r.status_code, (401, 403))

        # The origin's refusal (here a rotated CEK) is still a 404, not a 416.
        await self._rotate_on_alpha(obj_id)
        for method in (b.client.get, b.client.head):
            r = await method(url, headers={**bob, **late})
            self.assertEqual(r.status_code, 404)

    async def test_grantee_blob_streams_through_from_a_fake_origin(self):
        """The grantee's side passes the origin's bytes on as they arrive (the
        fake origin holds back the rest until the first piece has gone out),
        sends the grantee's Range and If-Range on a signed request with no
        content coding, and releases the origin's response at the end."""
        ct = os.urandom(300_000)
        obj_id, grantee, grant, bob = await self._shared_with_bob(ct)
        b = self.domains["beta.example"]
        async with get_session(b.engine) as s:
            _, beta_pub = await fed.get_or_create_signing_key(s)
        url = f"/media/encrypted/federated/{grant.id}/blob"
        size = len(ct)
        gate = asyncio.Event()
        seen = []
        streams = []

        def origin(request):
            seen.append(request)
            if request.method == "HEAD":
                return httpx.Response(
                    200, headers={"content-length": str(size), "accept-ranges": "bytes"}
                )
            if request.headers.get("range") == "bytes=0-9":
                # An origin from before ranges: the whole ciphertext.
                return httpx.Response(200, content=ct)
            body = ct[1000:]
            stream = _GatedStream(
                [body[:4096], body[4096:100_000], body[100_000:]], gate
            )
            streams.append(stream)
            return httpx.Response(
                206,
                headers={
                    "content-length": str(len(body)),
                    "content-range": f"bytes 1000-{size - 1}/{size}",
                    "accept-ranges": "bytes",
                    "x-origin-only": "not passed on",
                },
                stream=stream,
            )

        self._blob_transport(httpx.MockTransport(origin))

        def opened(message):
            if message["body"]:
                gate.set()

        status, headers, bodies = await _asgi_call(
            b.app,
            "GET",
            url,
            {**bob, "Range": "bytes=1000-", "If-Range": '"v1"'},
            on_body=opened,
        )
        self.assertEqual(status, 206)
        self.assertEqual(
            headers[b"content-range"], f"bytes 1000-{size - 1}/{size}".encode()
        )
        self.assertEqual(headers[b"content-length"], str(size - 1000).encode())
        self.assertEqual(headers[b"accept-ranges"], b"bytes")
        self.assertEqual(headers[b"x-cek-version"], b"1")
        self.assertNotIn(b"x-origin-only", headers)
        pieces = [m["body"] for m in bodies if m["body"]]
        self.assertEqual(b"".join(pieces), ct[1000:])
        self.assertEqual(pieces[0], ct[1000:5096])
        self.assertTrue(all(m.get("more_body") for m in bodies[:-1]))
        self.assertTrue(streams[0].closed)

        request = seen[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "alpha.example")
        self.assertEqual(request.url.path, f"/federation/media/blob/{obj_id}")
        self.assertEqual(
            parse_qs(request.url.query.decode()),
            {"cek_version": ["1"], "for": [grantee]},
        )
        self.assertEqual(request.headers["range"], "bytes=1000-")
        self.assertEqual(request.headers["if-range"], '"v1"')
        self.assertEqual(request.headers["accept-encoding"], "identity")
        self.assertNotIn("authorization", request.headers)  # bob's token stays
        self.assertTrue(
            fed.verify_request_sig(
                "GET",
                request.url.path,
                request.headers[fed.REQUEST_DATE_HEADER],
                request.headers[fed.REQUEST_SIGNATURE_HEADER],
                beta_pub,
            )
        )

        r = await b.client.get(url, headers={**bob, "Range": "bytes=0-9"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, ct)
        self.assertEqual(r.headers["content-length"], str(size))

        r = await b.client.head(url, headers=bob)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-length"], str(size))
        self.assertEqual(r.headers["x-cek-version"], "1")
        self.assertEqual(r.content, b"")
        request = seen[-1]
        self.assertEqual(request.method, "HEAD")
        self.assertNotIn("range", request.headers)
        self.assertTrue(
            fed.verify_request_sig(
                "HEAD",
                request.url.path,
                request.headers[fed.REQUEST_DATE_HEADER],
                request.headers[fed.REQUEST_SIGNATURE_HEADER],
                beta_pub,
            )
        )
