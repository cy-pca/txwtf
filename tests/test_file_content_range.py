"""Range, HEAD and conditional requests on stored files (cy-pca/txwtf#44).

``/social/files/{id}/content`` and ``/media/encrypted/{id}`` stream from
``StorageBackend.open_reader`` through ``txwtf.api.blob_response``. The
endpoint tests store their files through the configured backend, so the
SeaweedFS lane runs them against S3; ``TestS3Reader`` covers the S3 reader
with a fake client everywhere else.
"""

import asyncio
import base64
import contextlib
import hashlib
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from asgi_lifespan import LifespanManager
from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.api.blob_response import (
    ByteRange,
    RangeNotSatisfiable,
    if_range_holds,
    none_match,
    parse_range,
)
from txwtf.core import gen_user, register_user, upload_access
from txwtf.core.db import get_session
from txwtf.core.model import StorageBackendType, UserFile
from txwtf.core.storage import (
    READ_CHUNK_SIZE,
    BytesReader,
    FileReader,
    FilesystemStorageBackend,
    S3StorageBackend,
    StorageConfig,
    get_storage_backend,
    init_storage_backend,
    shutdown_storage_backend,
)


class TestParseRange(unittest.TestCase):
    def test_one_range(self):
        cases = {
            "bytes=0-": (0, 999),
            "bytes=0-499": (0, 499),
            "bytes=500-": (500, 999),
            "bytes=-500": (500, 999),
            "bytes=-5000": (0, 999),  # a suffix longer than the object: all of it
            "bytes=900-5000": (900, 999),  # past the end: clamped
            "bytes=999-999": (999, 999),
            "Bytes = 0-9": (0, 9),
            "bytes=0-9,": (0, 9),  # an empty list element
        }
        for header, (start, end) in cases.items():
            self.assertEqual(parse_range(header, 1000), ByteRange(start, end), header)

    def test_unsatisfiable(self):
        for header, size in (
            ("bytes=1000-", 1000),
            ("bytes=1000-2000", 1000),
            ("bytes=-0", 1000),
            ("bytes=0-", 0),
            ("bytes=-5", 0),
        ):
            with self.assertRaises(RangeNotSatisfiable, msg=header):
                parse_range(header, size)

    def test_ignored(self):
        for header in (
            None,
            "",
            "bytes",
            "bytes=",
            "bytes=-",
            "bytes=abc",
            "bytes=5-2",
            "items=0-9",
            "bytes=0-1,5-6",
            "bytes=+1-2",
            "bytes=1-+2",
            "bytes=٣-5",  # not an ASCII digit
            "bytes=" + "9" * 5000 + "-",
        ):
            self.assertIsNone(parse_range(header, 1000), header)

    def test_if_none_match(self):
        self.assertTrue(none_match('"abc"', "abc"))
        self.assertTrue(none_match('W/"abc"', "abc"))  # weak comparison
        self.assertTrue(none_match('"x", "abc"', "abc"))
        self.assertTrue(none_match("*", None))
        self.assertFalse(none_match('"x"', "abc"))
        self.assertFalse(none_match('"abc"', None))
        self.assertFalse(none_match(None, "abc"))

    def test_if_range(self):
        self.assertTrue(if_range_holds(None, "abc"))
        self.assertTrue(if_range_holds('"abc"', "abc"))
        self.assertFalse(if_range_holds('W/"abc"', "abc"))  # strong comparison
        self.assertFalse(if_range_holds('"x"', "abc"))
        self.assertFalse(if_range_holds("Sat, 19 Dec 2026 00:00:00 GMT", "abc"))
        self.assertFalse(if_range_holds('"abc"', None))


async def _collect(agen):
    return [chunk async for chunk in agen]


class TestReaders(unittest.IsolatedAsyncioTestCase):
    async def test_bytes_reader(self):
        reader = BytesReader(b"0123456789")
        self.assertEqual(reader.size, 10)
        chunks = await _collect(reader.iter_range(2, 8, chunk_size=3))
        self.assertEqual(chunks, [b"234", b"567", b"8"])
        self.assertEqual(b"".join(await _collect(reader.iter_range())), b"0123456789")
        self.assertEqual(await _collect(reader.iter_range(10)), [])
        with self.assertRaises(ValueError):
            await _collect(reader.iter_range(11))
        with self.assertRaises(ValueError):
            await _collect(reader.iter_range(5, 4))

    async def test_file_reader(self):
        data = os.urandom(300_000)
        with tempfile.TemporaryDirectory() as tmp:
            backend = FilesystemStorageBackend(StorageConfig(fs_base_path=tmp))
            Path(tmp, "a").mkdir()
            Path(tmp, "a", "blob.bin").write_bytes(data)
            Path(tmp, "a", "empty.bin").write_bytes(b"")

            reader = await backend.open_reader("a/blob.bin")
            self.assertIsInstance(reader, FileReader)
            self.assertEqual(reader.size, len(data))
            chunks = await _collect(reader.iter_range(100, 200_000, chunk_size=65536))
            self.assertEqual(b"".join(chunks), data[100:200_001])
            self.assertLessEqual(max(map(len, chunks)), 65536)
            self.assertEqual(b"".join(await _collect(reader.iter_range())), data)
            self.assertEqual(await _collect(reader.iter_range(len(data))), [])

            empty = await backend.open_reader("a/empty.bin")
            self.assertEqual(empty.size, 0)
            self.assertEqual(await _collect(empty.iter_range()), [])

            for missing in ("a/nope.bin", "a", "a/blob.bin/x"):
                with self.assertRaises(FileNotFoundError, msg=missing):
                    await backend.open_reader(missing)


class _FakeBody:
    def __init__(self, data):
        self._data = data
        self.closed = False

    async def iter_chunks(self, chunk_size):
        for at in range(0, len(self._data), chunk_size):
            yield self._data[at : at + chunk_size]

    async def read(self):
        return self._data

    def close(self):
        self.closed = True


class _FakeS3:
    """The calls S3StorageBackend makes, on a dict of objects: one client,
    opened with ``max_pool_connections``."""

    def __init__(self, objects, max_pool_connections=None):
        self.objects = objects
        self.max_pool_connections = max_pool_connections
        self.calls = []
        self.bodies = []
        self.opened = 0
        self.closed = 0

    async def __aenter__(self):
        self.opened += 1
        return self

    async def __aexit__(self, *exc):
        self.closed += 1
        return False

    async def head_object(self, Bucket, Key):
        self.calls.append(("head", Key))
        if Key == "forbidden":
            raise ClientError(
                {"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
                "HeadObject",
            )
        if Key not in self.objects:
            raise ClientError(
                {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )
        return {"ContentLength": len(self.objects[Key])}

    async def get_object(self, Bucket, Key, Range=None):
        self.calls.append(("get", Key, Range))
        data = self.objects[Key]
        if Range is not None:
            first, last = Range[len("bytes=") :].split("-")
            data = data[int(first) : int(last) + 1]
        body = _FakeBody(data)
        self.bodies.append(body)
        return {"Body": body}

    async def put_object(self, Bucket, Key, Body, ContentType, Metadata):
        self.calls.append(("put", Key))
        self.objects[Key] = Body

    async def delete_object(self, Bucket, Key):
        self.calls.append(("delete", Key))
        self.objects.pop(Key, None)

    async def generate_presigned_url(self, method, Params, ExpiresIn):
        return f"https://s3.test/{Params['Key']}"


class _FakeS3Backend:
    """An S3StorageBackend whose clients are ``_FakeS3``s: ``clients`` lists
    every one it opened, ``ops`` and ``streams`` by their pool size."""

    def __init__(self, objects):
        self.objects = objects
        self.clients = []
        self.backend = S3StorageBackend(
            StorageConfig(
                s3_bucket="b", s3_max_pool_connections=7, s3_max_stream_connections=11
            )
        )
        self.backend._open_client = self._open_client

    def _open_client(self, max_pool_connections):
        client = _FakeS3(self.objects, max_pool_connections)
        self.clients.append(client)
        return client

    def by_pool(self, size):
        return [c for c in self.clients if c.max_pool_connections == size]


class TestS3Reader(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.data = os.urandom(10_000)
        self.s3 = _FakeS3Backend({"k": self.data, "empty": b""})
        self.backend = self.s3.backend

    async def asyncTearDown(self):
        await self.backend.close()

    def _clients(self):
        """(the operations client, the streaming client), each opened once."""
        (ops,) = self.s3.by_pool(7)
        (streams,) = self.s3.by_pool(11)
        return ops, streams

    async def test_ranged_get(self):
        reader = await self.backend.open_reader("k")
        self.assertEqual(reader.size, len(self.data))
        chunks = await _collect(reader.iter_range(10, 4_009, chunk_size=1000))
        self.assertEqual(b"".join(chunks), self.data[10:4_010])
        self.assertEqual(len(chunks), 4)
        ops, streams = self._clients()
        # The HEAD went to the operations client, the GET to the streaming one.
        self.assertEqual(ops.calls, [("head", "k")])
        self.assertEqual(streams.calls, [("get", "k", "bytes=10-4009")])
        self.assertTrue(streams.bodies[-1].closed)
        # The whole object: no Range header, on the same streaming client.
        self.assertEqual(b"".join(await _collect(reader.iter_range())), self.data)
        self.assertEqual(streams.calls[-1], ("get", "k", None))
        # A second response reuses both clients.
        reader = await self.backend.open_reader("k")
        await _collect(reader.iter_range(0, 9))
        self.assertEqual(self._clients(), (ops, streams))
        self.assertEqual((ops.opened, streams.opened), (1, 1))
        self.assertEqual((ops.closed, streams.closed), (0, 0))

    async def test_early_close_releases_the_body(self):
        reader = await self.backend.open_reader("k")
        agen = reader.iter_range(chunk_size=100)
        await agen.__anext__()
        await agen.aclose()
        _, streams = self._clients()
        self.assertTrue(streams.bodies[-1].closed)

    async def test_aclose_without_reading(self):
        reader = await self.backend.open_reader("k")
        await reader.aclose()
        await reader.aclose()
        (ops,) = self.s3.by_pool(7)
        self.assertEqual(self.s3.by_pool(11), [])  # no GET, no streaming client
        self.assertEqual(ops.closed, 0)  # the backend's, not the reader's

    async def test_empty_and_missing(self):
        reader = await self.backend.open_reader("empty")
        self.assertEqual(await _collect(reader.iter_range()), [])
        with self.assertRaises(FileNotFoundError):
            await self.backend.open_reader("nope")
        with self.assertRaises(ClientError):  # not a missing key: passed on
            await self.backend.open_reader("forbidden")
        # No GET for an empty object; one client for all three HEADs.
        self.assertEqual(self.s3.by_pool(11), [])
        (ops,) = self.s3.by_pool(7)
        self.assertEqual([c[0] for c in ops.calls], ["head"] * 3)


class TestS3SharedClients(unittest.IsolatedAsyncioTestCase):
    """S3StorageBackend keeps its clients open across operations, opens each
    once on its event loop, and closes them at shutdown."""

    async def test_every_operation_shares_one_client(self):
        s3 = _FakeS3Backend({})
        backend = s3.backend
        stored = await backend.store(b"hello", "a.txt", "text/plain", 1)
        self.assertEqual(await backend.retrieve(stored.storage_key), b"hello")
        self.assertTrue(await backend.exists(stored.storage_key))
        await backend.update(stored.storage_key, b"bye", "a.txt", "text/plain", 1)
        self.assertTrue(await backend.get_url(stored.storage_key))
        self.assertTrue(await backend.delete(stored.storage_key))
        self.assertFalse(await backend.exists(stored.storage_key))
        (ops,) = s3.clients
        self.assertEqual(ops.max_pool_connections, 7)
        self.assertEqual(
            [c[0] for c in ops.calls],
            ["put", "get", "head", "put", "delete", "head"],
        )
        self.assertEqual((ops.opened, ops.closed), (1, 0))
        await backend.close()
        self.assertEqual(ops.closed, 1)
        await backend.close()  # twice is fine
        self.assertEqual(ops.closed, 1)
        # Still usable after a close: a new client.
        self.assertFalse(await backend.exists("nope"))
        self.assertEqual(len(s3.clients), 2)
        await backend.close()

    async def test_concurrent_first_use_opens_one_client(self):
        s3 = _FakeS3Backend({"k": b"x"})
        opening = asyncio.Event()
        release = asyncio.Event()
        real_open = s3._open_client

        def slow_open(max_pool_connections):
            client = real_open(max_pool_connections)
            enter = client.__aenter__

            async def slow_enter():
                opening.set()
                await release.wait()
                return await enter()

            client.__aenter__ = slow_enter
            return client

        s3.backend._open_client = slow_open
        calls = [asyncio.ensure_future(s3.backend.exists("k")) for _ in range(10)]
        await opening.wait()
        release.set()
        self.assertEqual(await asyncio.gather(*calls), [True] * 10)
        self.assertEqual(len(s3.clients), 1)
        await s3.backend.close()

    async def test_shutdown_closes_the_clients(self):
        s3 = _FakeS3Backend({"k": b"0123456789"})
        with mock.patch("txwtf.core.storage.S3StorageBackend", return_value=s3.backend):
            backend = await init_storage_backend(
                StorageConfig(backend_type=StorageBackendType.S3, s3_bucket="b")
            )
        self.assertIs(backend, s3.backend)
        reader = await backend.open_reader("k")
        self.assertEqual(b"".join(await _collect(reader.iter_range())), b"0123456789")
        await shutdown_storage_backend()
        self.assertEqual(len(s3.clients), 2)
        self.assertEqual([(c.opened, c.closed) for c in s3.clients], [(1, 1)] * 2)

    async def test_init_again_closes_the_old_backend(self):
        s3 = _FakeS3Backend({"k": b"x"})
        with mock.patch("txwtf.core.storage.S3StorageBackend", return_value=s3.backend):
            await init_storage_backend(
                StorageConfig(backend_type=StorageBackendType.S3, s3_bucket="b")
            )
        await s3.backend.exists("k")
        with tempfile.TemporaryDirectory() as tmp:
            await init_storage_backend(StorageConfig(fs_base_path=tmp))
            await shutdown_storage_backend()
        self.assertEqual([(c.opened, c.closed) for c in s3.clients], [(1, 1)])


class TestS3ClientLoops(unittest.TestCase):
    def test_a_new_event_loop_gets_a_new_client(self):
        s3 = _FakeS3Backend({"k": b"x"})
        # Each asyncio.run is a new loop, as each test's is.
        self.assertTrue(asyncio.run(s3.backend.exists("k")))
        self.assertTrue(asyncio.run(s3.backend.exists("k")))
        self.assertEqual(len(s3.clients), 2)
        # The first loop's client was dropped, not closed from the second
        # loop; the second is closed on its own loop.
        self.assertEqual([c.closed for c in s3.clients], [0, 0])

        async def twice_then_close():
            await s3.backend.exists("k")
            await s3.backend.exists("k")
            await s3.backend.close()

        asyncio.run(twice_then_close())
        self.assertEqual(len(s3.clients), 3)
        self.assertEqual(s3.clients[-1].closed, 1)


class TestS3ClientConfig(unittest.IsolatedAsyncioTestCase):
    async def test_pool_sizes_reach_botocore(self):
        backend = S3StorageBackend(
            StorageConfig(
                s3_bucket="b",
                s3_endpoint_url="http://127.0.0.1:9",
                s3_region="us-east-1",
                s3_access_key="k",
                s3_secret_key="s",
                s3_max_pool_connections=5,
                s3_max_stream_connections=50,
            )
        )
        try:
            ops = await backend._client()
            streams = await backend._stream_client()
            self.assertEqual(ops.meta.config.max_pool_connections, 5)
            self.assertEqual(streams.meta.config.max_pool_connections, 50)
            self.assertIsNot(ops, streams)
            self.assertIs(await backend._client(), ops)
        finally:
            await backend.close()

    def test_from_env(self):
        names = (
            "TXWTF_STORAGE_S3_MAX_POOL_CONNECTIONS",
            "TXWTF_STORAGE_S3_MAX_STREAM_CONNECTIONS",
        )
        with mock.patch.dict(os.environ):
            for name in names:
                os.environ.pop(name, None)
            config = StorageConfig.from_env()
            self.assertEqual(
                (config.s3_max_pool_connections, config.s3_max_stream_connections),
                (32, 100),
            )
            # Empty is the default (compose passes ${VAR:-}).
            os.environ.update({names[0]: "", names[1]: " "})
            config = StorageConfig.from_env()
            self.assertEqual(
                (config.s3_max_pool_connections, config.s3_max_stream_connections),
                (32, 100),
            )
            os.environ.update({names[0]: "8", names[1]: "250"})
            config = StorageConfig.from_env()
            self.assertEqual(
                (config.s3_max_pool_connections, config.s3_max_stream_connections),
                (8, 250),
            )
            for bad in ("0", "-1", "many"):
                os.environ[names[1]] = bad
                with self.assertRaises(ValueError, msg=bad):
                    StorageConfig.from_env()


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


class TestFileContentEndpoint(unittest.IsolatedAsyncioTestCase):
    """The content endpoint's Range, HEAD, 304 and streaming, and its
    authorization, unchanged for every method."""

    async def asyncSetUp(self):
        self._saved_key = upload_access._SIGNING_KEY
        self._app = create_app(jwt_secret="file-content-range-test-secret")

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        upload_access._SIGNING_KEY = self._saved_key

    @contextlib.asynccontextmanager
    async def _app_client(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                yield manager, ac

    async def _user(self, ac):
        """A user in the default group: (id, auth headers)."""
        fake = gen_user()
        username = f"{fake.username[:20]}_{uuid.uuid4().hex[:8]}"
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                username,
                fake.password,
                fake.password,
                fake.name,
                f"{uuid.uuid4().hex[:8]}_{fake.email}",
                add_user_to_default_group=True,
            )
            user_id = user.id
        resp = await ac.post(
            "/user/login", json={"username": username, "password": fake.password}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user_id, {"Authorization": f"Bearer {resp.json()['token']}"}

    async def _file(self, owner_id, data, *, is_private, is_global=False, mime=None):
        """Store ``data`` through the configured backend and record it."""
        mime = mime or "application/octet-stream"
        stored = await get_storage_backend().store(data, "blob.bin", mime, owner_id)
        async with get_session(self._app._engine) as session:
            uf = UserFile(
                user_id=owner_id,
                original_name="blob.bin",
                mime_type=mime,
                file_size=len(data),
                storage_backend=stored.backend_type,
                storage_key=stored.storage_key,
                checksum_sha256=hashlib.sha256(data).hexdigest(),
                is_private=is_private,
                is_global=is_global,
            )
            session.add(uf)
            await session.commit()
            await session.refresh(uf)
            return uf.id, uf.storage_key

    async def test_ranges_head_and_conditionals(self):
        data = os.urandom(300_000)
        n = len(data)
        etag = f'"{hashlib.sha256(data).hexdigest()}"'
        async with self._app_client() as (_manager, ac):
            await self._user(ac)  # the first user is the instance's admin
            owner_id, auth = await self._user(ac)
            file_id, _ = await self._file(owner_id, data, is_private=True)
            url = f"/social/files/{file_id}/content"

            full = await ac.get(url, headers=auth)
            self.assertEqual(full.status_code, 200, full.text)
            self.assertEqual(full.content, data)
            self.assertEqual(full.headers["content-length"], str(n))
            self.assertEqual(full.headers["accept-ranges"], "bytes")
            self.assertEqual(full.headers["etag"], etag)
            self.assertEqual(
                full.headers["cache-control"], "private, max-age=0, must-revalidate"
            )
            self.assertNotIn("content-range", full.headers)

            for header, start, end in (
                ("bytes=0-", 0, n - 1),
                ("bytes=-500", n - 500, n - 1),
                ("bytes=1000-1999", 1000, 1999),
                ("bytes=0-0", 0, 0),
                (f"bytes={n - 10}-{n + 100}", n - 10, n - 1),  # past EOF: clamped
            ):
                r = await ac.get(url, headers={**auth, "Range": header})
                self.assertEqual(r.status_code, 206, header)
                self.assertEqual(r.content, data[start : end + 1], header)
                self.assertEqual(
                    r.headers["content-range"], f"bytes {start}-{end}/{n}", header
                )
                self.assertEqual(r.headers["content-length"], str(end - start + 1))
                self.assertEqual(r.headers["etag"], etag)
                self.assertEqual(
                    r.headers["cache-control"], full.headers["cache-control"]
                )

            for header in (f"bytes={n}-", f"bytes={n + 5}-{n + 9}", "bytes=-0"):
                r = await ac.get(url, headers={**auth, "Range": header})
                self.assertEqual(r.status_code, 416, header)
                self.assertEqual(r.headers["content-range"], f"bytes */{n}", header)
                self.assertEqual(r.content, b"")

            # Not one byte range: ignored, the whole object.
            for header in ("bytes=abc", "bytes=9-3", "items=0-9", "bytes=0-1,5-6"):
                r = await ac.get(url, headers={**auth, "Range": header})
                self.assertEqual(r.status_code, 200, header)
                self.assertEqual(r.content, data, header)

            head = await ac.head(url, headers=auth)
            self.assertEqual(head.status_code, 200, head.text)
            self.assertEqual(head.content, b"")
            self.assertEqual(head.headers["content-length"], str(n))
            self.assertEqual(head.headers["etag"], etag)
            self.assertEqual(head.headers["accept-ranges"], "bytes")
            self.assertEqual(head.headers["content-type"], "application/octet-stream")
            # Range is defined for GET only.
            head = await ac.head(url, headers={**auth, "Range": "bytes=0-9"})
            self.assertEqual(head.status_code, 200)
            self.assertEqual(head.headers["content-length"], str(n))

            for inm in (etag, f"W/{etag}", f'"other", {etag}', "*"):
                for method in (ac.get, ac.head):
                    r = await method(url, headers={**auth, "If-None-Match": inm})
                    self.assertEqual(r.status_code, 304, inm)
                    self.assertEqual(r.content, b"")
                    self.assertEqual(r.headers["etag"], etag)
                    self.assertEqual(
                        r.headers["cache-control"], full.headers["cache-control"]
                    )
            r = await ac.get(url, headers={**auth, "If-None-Match": '"other"'})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.content, data)

            r = await ac.get(
                url, headers={**auth, "Range": "bytes=10-19", "If-Range": etag}
            )
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, data[10:20])
            for if_range in ('"stale"', f"W/{etag}", "Sat, 19 Dec 2026 00:00:00 GMT"):
                r = await ac.get(
                    url, headers={**auth, "Range": "bytes=10-19", "If-Range": if_range}
                )
                self.assertEqual(r.status_code, 200, if_range)
                self.assertEqual(r.content, data, if_range)

    async def test_authorization_is_unchanged(self):
        data = os.urandom(5000)
        etag = f'"{hashlib.sha256(data).hexdigest()}"'
        async with self._app_client() as (_manager, ac):
            await self._user(ac)  # the first user is the instance's admin
            owner_id, owner = await self._user(ac)
            _other_id, other = await self._user(ac)
            private_id, private_key = await self._file(owner_id, data, is_private=True)
            listed_id, _ = await self._file(owner_id, data, is_private=False)
            public_id, _ = await self._file(
                owner_id, data, is_private=False, is_global=True, mime="image/png"
            )

            def url(file_id):
                return f"/social/files/{file_id}/content"

            # Every method and header refuses as a plain GET does: a 304 or a
            # 416 never answers a caller who may not read the file.
            probes = (
                {},
                {"Range": "bytes=0-9"},
                {"Range": "bytes=999999-"},
                {"If-None-Match": etag},
                {"If-None-Match": "*"},
            )
            for file_id in (private_id, listed_id):
                for extra in probes:
                    for method in (ac.get, ac.head):
                        r = await method(url(file_id), headers=extra)
                        self.assertEqual(r.status_code, 401, (file_id, extra))
                        r = await method(url(file_id), headers={**other, **extra})
                        self.assertEqual(r.status_code, 403, (file_id, extra))
                r = await ac.get(url(file_id), headers=owner)
                self.assertEqual(r.status_code, 200)

            # A public global asset: anonymous, cached publicly, ranged.
            # nicotina loads these as an image src with a plain GET.
            r = await ac.get(url(public_id))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.content, data)
            self.assertEqual(r.headers["content-type"], "image/png")
            self.assertEqual(r.headers["cache-control"], "public, max-age=86400")
            self.assertTrue(r.headers["content-disposition"].startswith("inline"))
            self.assertNotIn("x-content-type-options", r.headers)
            r = await ac.get(url(public_id), headers={"Range": "bytes=100-"})
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, data[100:])
            self.assertEqual(r.headers["cache-control"], "public, max-age=86400")
            r = await ac.head(url(public_id))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-length"], str(len(data)))
            r = await ac.get(url(public_id), headers={"If-None-Match": etag})
            self.assertEqual(r.status_code, 304)
            r = await ac.get(f"{url(public_id)}?download=true")
            self.assertTrue(r.headers["content-disposition"].startswith("attachment"))

            # A signed URL: the /uploads mount's headers, for ranges and HEAD.
            upload_access.set_upload_signing_key("file-content-range-signing")
            query = upload_access.sign_storage_key(private_key)
            for method, extra, status in (
                (ac.get, {}, 200),
                (ac.get, {"Range": "bytes=0-99"}, 206),
                (ac.head, {}, 200),
            ):
                r = await method(f"{url(private_id)}?{query}", headers=extra)
                self.assertEqual(r.status_code, status, extra)
                self.assertTrue(
                    r.headers["content-disposition"].startswith("attachment")
                )
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
                self.assertEqual(
                    r.headers["content-security-policy"], "default-src 'none'; sandbox"
                )
                self.assertEqual(
                    r.headers["cache-control"], "private, max-age=0, must-revalidate"
                )

            # A file record whose bytes are gone.
            missing_id, _ = await self._file(owner_id, b"x", is_private=True)
            async with get_session(self._app._engine) as session:
                uf = await session.get(UserFile, missing_id)
                uf.storage_key = f"no/such/{uuid.uuid4().hex}.bin"
                session.add(uf)
                await session.commit()
            for method in (ac.get, ac.head):
                r = await method(url(missing_id), headers=owner)
                self.assertEqual(r.status_code, 404)

    async def test_a_large_file_streams(self):
        """8 MiB goes out in pieces of at most READ_CHUNK_SIZE, from the
        backend's ranged reader; the whole-object read is never used."""
        data = os.urandom(8 * 1024 * 1024)
        async with self._app_client() as (manager, ac):
            await self._user(ac)
            owner_id, auth = await self._user(ac)
            file_id, _ = await self._file(owner_id, data, is_private=True)
            backend_cls = type(get_storage_backend())
            with mock.patch.object(
                backend_cls,
                "retrieve",
                side_effect=AssertionError("read the whole object"),
            ):
                for range_header, expect in (
                    (None, data),
                    ("bytes=4000000-4999999", data[4_000_000:5_000_000]),
                ):
                    status, headers, bodies = await self._asgi_get(
                        manager.app,
                        f"/social/files/{file_id}/content",
                        auth,
                        range_header,
                    )
                    self.assertEqual(status, 200 if range_header is None else 206)
                    self.assertEqual(
                        headers[b"content-length"], str(len(expect)).encode()
                    )
                    pieces = [m["body"] for m in bodies if m["body"]]
                    self.assertEqual(b"".join(pieces), expect)
                    self.assertGreaterEqual(len(pieces), len(expect) // READ_CHUNK_SIZE)
                    self.assertLessEqual(max(map(len, pieces)), READ_CHUNK_SIZE)
                    self.assertTrue(all(m.get("more_body") for m in bodies[:-1]))
                    self.assertFalse(bodies[-1].get("more_body", False))

    async def _asgi_get(self, app, path, headers, range_header):
        """GET ``path`` on the ASGI app itself, recording each message sent."""
        raw = [(b"host", b"localhost")]
        raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        if range_header:
            raw.append((b"range", range_header.encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": raw,
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 80),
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

        await app(scope, receive, send)
        done.set()
        start = next(m for m in sent if m["type"] == "http.response.start")
        bodies = [m for m in sent if m["type"] == "http.response.body"]
        return start["status"], dict(start["headers"]), bodies

    async def test_encrypted_media_ranges(self):
        ciphertext = os.urandom(50_000)
        async with self._app_client() as (_manager, ac):
            await self._user(ac)
            _owner_id, owner = await self._user(ac)
            _other_id, other = await self._user(ac)
            up = await ac.post(
                "/media/encrypted",
                headers=owner,
                files={"file": ("enc.bin", ciphertext, "application/octet-stream")},
                data={
                    "original_name": "secret.png",
                    "checksum_sha256": "0" * 64,
                    "encryption_algorithm": "xchacha20poly1305",
                    "encryption_nonce": _b64(b"n" * 24),
                    "self_wrapped_cek": _b64(b"owner-sealed-cek"),
                    "grantee_identity_key_id": "owner-key-1",
                },
            )
            self.assertEqual(up.status_code, 200, up.text)
            url = f"/media/encrypted/{up.json()['id']}"

            r = await ac.get(url, headers=owner)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.content, ciphertext)
            self.assertEqual(r.headers["accept-ranges"], "bytes")
            self.assertEqual(r.headers["x-cek-version"], "1")
            self.assertEqual(
                r.headers["content-disposition"], "attachment; filename=encrypted.bin"
            )
            self.assertNotIn("etag", r.headers)

            r = await ac.get(url, headers={**owner, "Range": "bytes=-100"})
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, ciphertext[-100:])
            self.assertEqual(
                r.headers["content-range"],
                f"bytes {len(ciphertext) - 100}-{len(ciphertext) - 1}/{len(ciphertext)}",
            )
            self.assertEqual(r.headers["x-cek-version"], "1")
            # No ETag, so If-Range never holds: the whole ciphertext.
            r = await ac.get(
                url, headers={**owner, "Range": "bytes=0-9", "If-Range": '"x"'}
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.content, ciphertext)

            r = await ac.head(url, headers=owner)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-length"], str(len(ciphertext)))
            self.assertEqual(r.content, b"")

            for method in (ac.get, ac.head):
                r = await method(url, headers={**other, "Range": "bytes=0-9"})
                self.assertEqual(r.status_code, 403)
                r = await method(url)
                self.assertIn(r.status_code, (401, 403))

    async def test_uploads_mount_already_ranges(self):
        """``/uploads`` is Starlette's StaticFiles, which already answers
        Range, HEAD and If-None-Match; the mount's headers stay."""
        data = os.urandom(5000)
        async with self._app_client() as (_manager, ac):
            if not isinstance(get_storage_backend(), FilesystemStorageBackend):
                self.skipTest("the /uploads mount serves the filesystem backend")
            await self._user(ac)
            owner_id, _ = await self._user(ac)
            _, key = await self._file(owner_id, data, is_private=False)
            url = f"/uploads/{key}"
            r = await ac.get(url, headers={"Range": "bytes=10-19"})
            self.assertEqual(r.status_code, 206, r.text)
            self.assertEqual(r.content, data[10:20])
            self.assertEqual(r.headers["content-disposition"], "attachment")
            self.assertEqual(r.headers["x-content-type-options"], "nosniff")
            r = await ac.head(url)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-length"], str(len(data)))
            r = await ac.get(url, headers={"If-None-Match": r.headers["etag"]})
            self.assertEqual(r.status_code, 304)
