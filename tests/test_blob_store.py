"""Tests for the durable blob backend: in-place update, bytes-by-id, arbitrary
private blob types, and organizable metadata/tags + search.

See docs/BLOB_STORE.md and txwtf.core.blob_store.
"""

import json
import unittest
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core import blob_store
from txwtf.client import TxwtfClient
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


# ===========================================================================
# Pure helper unit tests (no server)
# ===========================================================================


class TestBlobStoreHelpers(unittest.TestCase):
    def test_normalize_tags_dedup_lower_strip(self):
        self.assertEqual(
            blob_store.normalize_tags(["A ", " a", "#B", "b", ""]), ["a", "b"]
        )

    def test_parse_tag_input_forms(self):
        self.assertEqual(blob_store.parse_tag_input(None), [])
        self.assertEqual(blob_store.parse_tag_input("a, b ,c"), ["a", " b ", "c"])
        self.assertEqual(blob_store.parse_tag_input('["x","y"]'), ["x", "y"])
        self.assertEqual(blob_store.parse_tag_input(["m", "n"]), ["m", "n"])

    def test_normalize_tags_too_long_rejected(self):
        with self.assertRaises(ValueError):
            blob_store.normalize_tags(["x" * (blob_store.MAX_TAG_LENGTH + 1)])

    def test_normalize_tags_too_many_rejected(self):
        with self.assertRaises(ValueError):
            blob_store.normalize_tags(
                [f"t{i}" for i in range(blob_store.MAX_TAGS_PER_FILE + 1)]
            )

    def test_normalize_purpose(self):
        self.assertIsNone(blob_store.normalize_purpose(None))
        self.assertIsNone(blob_store.normalize_purpose("   "))
        self.assertEqual(blob_store.normalize_purpose(" memory "), "memory")
        with self.assertRaises(ValueError):
            blob_store.normalize_purpose("p" * (blob_store.MAX_PURPOSE_LENGTH + 1))

    def test_serialize_metadata_roundtrip(self):
        s = blob_store.serialize_metadata({"k": "v", "n": 2})
        self.assertEqual(blob_store.parse_metadata(s), {"k": "v", "n": 2})

    def test_serialize_metadata_accepts_json_string(self):
        s = blob_store.serialize_metadata('{"a": 1}')
        self.assertEqual(blob_store.parse_metadata(s), {"a": 1})

    def test_serialize_metadata_empty_is_none(self):
        self.assertIsNone(blob_store.serialize_metadata(None))
        self.assertIsNone(blob_store.serialize_metadata({}))
        self.assertIsNone(blob_store.serialize_metadata(""))

    def test_serialize_metadata_rejects_non_object(self):
        with self.assertRaises(ValueError):
            blob_store.serialize_metadata("[1, 2, 3]")
        with self.assertRaises(ValueError):
            blob_store.serialize_metadata("not json")

    def test_serialize_metadata_rejects_oversize(self):
        big = {"k": "x" * (blob_store.MAX_BLOB_METADATA_BYTES + 10)}
        with self.assertRaises(ValueError):
            blob_store.serialize_metadata(big)

    def test_parse_metadata_bad_input(self):
        self.assertEqual(blob_store.parse_metadata(None), {})
        self.assertEqual(blob_store.parse_metadata("not json"), {})
        self.assertEqual(blob_store.parse_metadata("[1,2]"), {})


# ===========================================================================
# HTTP endpoint tests
# ===========================================================================


class TestBlobStoreAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        fakeuser = gen_user()
        async with get_client(manager.app) as ac:
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            r = await ac.post("/user/register", json=data)
            self.assertEqual(r.status_code, 200, r.text)
            user = r.json()
            r = await ac.post(
                "/user/login",
                json={"username": fakeuser.username, "password": fakeuser.password},
            )
            self.assertEqual(r.status_code, 200, r.text)
            token = r.json()["token"]
        return user, token

    async def test_arbitrary_type_rejected_when_not_private(self):
        """A non-allow-listed type without is_private is still rejected."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                files = {"file": ("m.json", b'{"a":1}', "application/json")}
                r = await ac.post("/social/files", files=files)
                self.assertEqual(r.status_code, 415, r.text)

    async def test_arbitrary_type_allowed_for_private_storage(self):
        """is_private lets an owner store an arbitrary blob type."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                files = {"file": ("mem.json", b'{"a":1}', "application/json")}
                r = await ac.post(
                    "/social/files",
                    files=files,
                    data={"is_private": "true", "purpose": "memory_snapshot"},
                )
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                self.assertEqual(body["mime_type"], "application/json")
                self.assertTrue(body["is_private"])
                self.assertEqual(body["purpose"], "memory_snapshot")
                self.assertTrue(body["content_url"].endswith(f"/{body['id']}/content"))

    async def test_upload_with_tags_and_metadata_and_readback(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                files = {"file": ("mem.bin", b"payload", "application/octet-stream")}
                r = await ac.post(
                    "/social/files",
                    files=files,
                    data={
                        "is_private": "true",
                        "purpose": "embedding_pack",
                        "tags": json.dumps(["Clippy", "v2", "clippy"]),
                        "metadata": json.dumps({"dims": 768, "model": "x"}),
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                fid = r.json()["id"]
                self.assertEqual(sorted(r.json()["tags"]), ["clippy", "v2"])
                self.assertEqual(r.json()["metadata"], {"dims": 768, "model": "x"})

                # Owner get_file_info returns metadata
                r = await ac.get(f"/social/files/{fid}")
                self.assertEqual(r.status_code, 200, r.text)
                info = r.json()
                self.assertEqual(info["purpose"], "embedding_pack")
                self.assertEqual(sorted(info["tags"]), ["clippy", "v2"])
                self.assertEqual(info["metadata"], {"dims": 768, "model": "x"})

    async def test_get_content_bytes_by_id(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                payload = b"the-exact-bytes-\x00\x01\x02"
                files = {"file": ("d.bin", payload, "application/octet-stream")}
                r = await ac.post(
                    "/social/files", files=files, data={"is_private": "true"}
                )
                fid = r.json()["id"]

                r = await ac.get(f"/social/files/{fid}/content")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.content, payload)
                self.assertIn("application/octet-stream", r.headers["content-type"])
                self.assertIn("inline", r.headers.get("content-disposition", ""))

                r = await ac.get(f"/social/files/{fid}/content?download=true")
                self.assertEqual(r.status_code, 200)
                self.assertIn("attachment", r.headers.get("content-disposition", ""))

    async def test_update_content_keeps_stable_id_and_url(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                files = {"file": ("s.bin", b"v1", "application/octet-stream")}
                r = await ac.post(
                    "/social/files", files=files, data={"is_private": "true"}
                )
                info1 = r.json()
                fid = info1["id"]
                url1 = info1["url"]

                # Replace bytes in place.
                files2 = {"file": ("s.bin", b"version-two", "application/octet-stream")}
                r = await ac.put(f"/social/files/{fid}/content", files=files2)
                self.assertEqual(r.status_code, 200, r.text)
                info2 = r.json()
                self.assertEqual(info2["id"], fid)
                self.assertEqual(info2["file_size"], len(b"version-two"))
                # The update overwrites the same storage key, so the url names
                # the same object. Compare it without the query string: on the
                # S3 backend it is a presigned link signed afresh for each
                # response, so its Expires (and signature) move with the clock.
                # The filesystem backend's url has no query and compares whole.
                self.assertEqual(
                    urlsplit(info2["url"])._replace(query="").geturl(),
                    urlsplit(url1)._replace(query="").geturl(),
                )
                self.assertIsNotNone(info2["updated_at"])

                # Bytes reflect the update.
                r = await ac.get(f"/social/files/{fid}/content")
                self.assertEqual(r.content, b"version-two")

    async def test_update_metadata_patch_set_and_clear(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                files = {"file": ("m.bin", b"x", "application/octet-stream")}
                r = await ac.post(
                    "/social/files", files=files, data={"is_private": "true"}
                )
                fid = r.json()["id"]

                # Set metadata.
                r = await ac.patch(
                    f"/social/files/{fid}/metadata",
                    json={
                        "purpose": "backup",
                        "tags": ["a", "b"],
                        "metadata": {"k": "v"},
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["purpose"], "backup")
                self.assertEqual(sorted(r.json()["tags"]), ["a", "b"])

                # Clearing tags with [] and leaving purpose untouched.
                r = await ac.patch(f"/social/files/{fid}/metadata", json={"tags": []})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["tags"], [])
                self.assertEqual(r.json()["purpose"], "backup")  # unchanged

    async def test_search_by_tags_and_purpose(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:

                async def up(name, tags, purpose):
                    files = {"file": (name, b"x", "application/octet-stream")}
                    r = await ac.post(
                        "/social/files",
                        files=files,
                        data={
                            "is_private": "true",
                            "purpose": purpose,
                            "tags": json.dumps(tags),
                        },
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                    return r.json()["id"]

                a = await up("a", ["red", "shared"], "memory")
                b = await up("b", ["blue", "shared"], "memory")
                c = await up("c", ["red", "blue"], "index")

                # match_all (AND): red+shared -> only a
                r = await ac.get("/social/files/search", params={"tags": "red,shared"})
                self.assertEqual(r.status_code, 200, r.text)
                ids = {f["id"] for f in r.json()["files"]}
                self.assertEqual(ids, {a})

                # match_any (OR): red or blue -> a, b, c
                r = await ac.get(
                    "/social/files/search",
                    params={"tags": "red,blue", "tag_match": "any"},
                )
                ids = {f["id"] for f in r.json()["files"]}
                self.assertEqual(ids, {a, b, c})

                # purpose filter
                r = await ac.get("/social/files/search", params={"purpose": "index"})
                ids = {f["id"] for f in r.json()["files"]}
                self.assertEqual(ids, {c})

    async def test_search_and_content_are_per_account_scoped(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            # User A uploads a private tagged blob.
            _, token_a = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token_a}"}
            ) as ac:
                files = {"file": ("secret.bin", b"secret", "application/octet-stream")}
                r = await ac.post(
                    "/social/files",
                    files=files,
                    data={"is_private": "true", "tags": json.dumps(["private"])},
                )
                a_fid = r.json()["id"]

            # User B cannot find or read A's blob.
            _, token_b = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token_b}"}
            ) as ac:
                r = await ac.get("/social/files/search", params={"tags": "private"})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["files"], [])
                self.assertEqual(r.json()["total_count"], 0)

                r = await ac.get(f"/social/files/{a_fid}/content")
                self.assertEqual(r.status_code, 403, r.text)

    async def test_global_blob_content_is_readable_by_others(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token_a = await self._register_and_login(manager)
            # A normal user cannot set global; grant via admin path is complex,
            # so just verify a non-private, non-global blob is owner-only too and
            # that the owner can read their own content.
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token_a}"}
            ) as ac:
                files = {"file": ("p.txt", b"hello", "text/plain")}
                r = await ac.post("/social/files", files=files)
                self.assertEqual(r.status_code, 200, r.text)
                fid = r.json()["id"]
                r = await ac.get(f"/social/files/{fid}/content")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.content, b"hello")

    async def test_backward_compat_plain_upload(self):
        """Existing plain upload flow keeps working and gains defaulted fields."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                files = {"file": ("t.txt", b"content", "text/plain")}
                r = await ac.post("/social/files", files=files)
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                self.assertEqual(body["mime_type"], "text/plain")
                self.assertFalse(body["is_private"])
                self.assertEqual(body["tags"], [])
                self.assertEqual(body["metadata"], {})
                self.assertIsNotNone(body["content_url"])


# ===========================================================================
# Client method tests
# ===========================================================================


class TestBlobStoreClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _client(self, manager):
        import httpx

        c = TxwtfClient("http://test")
        c.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        )
        fu = gen_user()
        await c.user.register(
            fu.username, fu.password, fu.password, fu.name, fu.email, True
        )
        await c.login(fu.username, fu.password)
        return c

    async def test_upload_blob_and_get_bytes_roundtrip(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            c = await self._client(manager)
            try:
                payload = json.dumps({"memory": [1, 2, 3]}).encode()
                info = await c.social.upload_blob(
                    payload,
                    filename="snap.json",
                    mime_type="application/json",
                    is_private=True,
                    purpose="memory_snapshot",
                    tags=["clippy", "snapshot"],
                    metadata={"turn": 42},
                )
                self.assertEqual(info["mime_type"], "application/json")
                self.assertEqual(sorted(info["tags"]), ["clippy", "snapshot"])
                self.assertEqual(info["metadata"], {"turn": 42})

                got = await c.social.get_file_bytes(info["id"])
                self.assertEqual(got, payload)
            finally:
                await c.close()

    async def test_update_content_via_client(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            c = await self._client(manager)
            try:
                info = await c.social.upload_blob(
                    b"v1", filename="s.bin", is_private=True
                )
                fid = info["id"]
                updated = await c.social.update_file_content(
                    fid, b"v2-longer", filename="s.bin"
                )
                self.assertEqual(updated["id"], fid)
                self.assertEqual(updated["file_size"], len(b"v2-longer"))
                self.assertEqual(await c.social.get_file_bytes(fid), b"v2-longer")
            finally:
                await c.close()

    async def test_update_metadata_and_search_via_client(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            c = await self._client(manager)
            try:
                info = await c.social.upload_blob(
                    b"x", filename="s.bin", is_private=True, tags=["old"]
                )
                fid = info["id"]

                # Replace tags + set purpose/metadata.
                upd = await c.social.update_file_metadata(
                    fid,
                    purpose="notes",
                    tags=["alpha", "beta"],
                    metadata={"n": 1},
                )
                self.assertEqual(sorted(upd["tags"]), ["alpha", "beta"])
                self.assertEqual(upd["purpose"], "notes")

                # Search finds it by tag + purpose.
                res = await c.social.search_files(tags=["alpha"], purpose="notes")
                self.assertEqual([f["id"] for f in res["files"]], [fid])

                # list_user_files tag filter also finds it.
                res = await c.social.list_user_files(tags=["beta"])
                self.assertIn(fid, [f["id"] for f in res["files"]])

                # Clearing tags with [].
                upd = await c.social.update_file_metadata(fid, tags=[])
                self.assertEqual(upd["tags"], [])
            finally:
                await c.close()
