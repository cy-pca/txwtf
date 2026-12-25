"""
Integration tests for S3 storage backend with SeaweedFS.

These tests verify the S3 storage backend works correctly when
SeaweedFS S3-compatible storage is available.

Requirements:
    - SeaweedFS S3 service running (use --seaweedfs flag or SeaweedFS override compose files)
    - Environment variables set:
        TXWTF_STORAGE_S3_BUCKET
        TXWTF_STORAGE_S3_ENDPOINT_URL
        TXWTF_STORAGE_S3_ACCESS_KEY
        TXWTF_STORAGE_S3_SECRET_KEY

Running with Docker:
    ./scripts/run-tests.sh --seaweedfs tests/test_storage_s3.py -v

    # Manual compose fallback
    docker compose -f docker-compose.test-suite.yml -f docker-compose.test-suite-seaweedfs.yml up -d
    docker compose -f docker-compose.test-suite.yml -f docker-compose.test-suite-seaweedfs.yml run --rm test-runner \
        pytest tests/test_storage_s3.py -v

Running locally (with SeaweedFS running):
    export TXWTF_STORAGE_S3_ENDPOINT_URL=http://localhost:8333
    export TXWTF_STORAGE_S3_BUCKET=txwtf-test
    export TXWTF_STORAGE_S3_ACCESS_KEY=your_key
    export TXWTF_STORAGE_S3_SECRET_KEY=your_secret
    pytest tests/test_storage_s3.py -v

Without those variables the session fixture starts a throwaway SeaweedFS
container itself (Docker required), using the test-only credentials in
seaweedfs/s3.json.
"""

import asyncio
import hashlib
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import AsyncGenerator, Generator, Optional

import pytest
import pytest_asyncio

from txwtf.core.model import StorageBackendType
from txwtf.core.storage import (
    S3StorageBackend,
    StorageConfig,
    StoredFile,
)

# These tests require a running SeaweedFS / S3-compatible endpoint, so they
# are only run as part of the full integration suite (Integration Tests
# (SeaweedFS S3 Storage) job in CI).  The unit-tests step deselects them via
# ``-m "not integration and not slow"``.
pytestmark = pytest.mark.integration


# =============================================================================
# Fixtures
# =============================================================================

SEAWEEDFS_IMAGE = "chrislusf/seaweedfs:4.48"
# Test-only S3 identities shared with the compose overrides.
SEAWEEDFS_S3_CONFIG = Path(__file__).resolve().parent.parent / "seaweedfs" / "s3.json"
# Overridable so parallel runs on one Docker daemon don't fight over a name.
SEAWEEDFS_CONTAINER_NAME = os.environ.get(
    "TXWTF_TEST_SEAWEEDFS_CONTAINER", f"txwtf-test-seaweedfs-{uuid.uuid4().hex[:8]}"
)
TEST_BUCKET = "txwtf-test"


def _s3_env_configured() -> bool:
    """Check if S3 environment variables are configured."""
    required = [
        "TXWTF_STORAGE_S3_BUCKET",
        "TXWTF_STORAGE_S3_ACCESS_KEY",
        "TXWTF_STORAGE_S3_SECRET_KEY",
    ]
    # Either endpoint URL for SeaweedFS/MinIO or region for AWS S3
    has_endpoint = bool(os.environ.get("TXWTF_STORAGE_S3_ENDPOINT_URL"))
    has_region = bool(os.environ.get("TXWTF_STORAGE_S3_REGION"))

    has_required = all(os.environ.get(k) for k in required)
    return has_required and (has_endpoint or has_region)


def _stop_seaweedfs_container(container_name: str) -> None:
    """Stop and remove the SeaweedFS test container and its anonymous /data volume."""
    subprocess.run(["docker", "rm", "-f", "-v", container_name], capture_output=True)


def _start_seaweedfs_container(container_name: str, bucket_name: str) -> Optional[str]:
    """
    Start a single-node SeaweedFS (``weed server -s3``) for testing and create
    ``bucket_name`` in it.

    The S3 port is published on an ephemeral 127.0.0.1 port.

    Returns the S3 endpoint URL if successful, None otherwise.
    """
    _stop_seaweedfs_container(container_name)

    result = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container_name,
            "-p",
            "127.0.0.1::8333",
            "-v",
            f"{SEAWEEDFS_S3_CONFIG}:/etc/seaweedfs/s3.json:ro",
            SEAWEEDFS_IMAGE,
            "server",
            "-s3",
            "-s3.config=/etc/seaweedfs/s3.json",
            "-master.telemetry=false",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"Failed to start SeaweedFS container: {result.stderr}")
        return None

    # `docker port` prints e.g. "127.0.0.1:49153"
    published = subprocess.run(
        ["docker", "port", container_name, "8333/tcp"],
        capture_output=True,
        text=True,
    ).stdout.split()
    if not published:
        print("Could not read the SeaweedFS container's published S3 port")
        _stop_seaweedfs_container(container_name)
        return None
    endpoint_url = f"http://127.0.0.1:{published[0].rsplit(':', 1)[-1]}"

    # Wait for the S3 gateway to answer its health endpoint
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{endpoint_url}/healthz", timeout=1) as resp:
                if resp.status == 200:
                    break
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(1)
    else:
        _stop_seaweedfs_container(container_name)
        return None

    # Create the bucket the same way scripts/seaweedfs-init.sh does
    create = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "sh",
            "-c",
            f'echo "s3.bucket.create -name {bucket_name}" | weed shell -master=127.0.0.1:9333'
            ' && echo "s3.bucket.list" | weed shell -master=127.0.0.1:9333',
        ],
        capture_output=True,
        text=True,
    )
    if bucket_name not in create.stdout:
        print(f"Failed to create bucket {bucket_name}: {create.stdout}{create.stderr}")
        _stop_seaweedfs_container(container_name)
        return None

    return endpoint_url


@pytest.fixture(scope="session")
def seaweedfs_docker() -> Generator[Optional[dict], None, None]:
    """
    Session-scoped fixture that provides SeaweedFS S3 configuration.

    If S3 environment variables are set, use those.
    Otherwise, start a SeaweedFS Docker container for local testing.

    Yields:
        Dict with S3 configuration, or None if not available.
    """
    # Check if S3 is already configured via environment
    if _s3_env_configured():
        print("\nUsing S3 from environment variables")
        yield {
            "bucket": os.environ["TXWTF_STORAGE_S3_BUCKET"],
            "endpoint_url": os.environ.get("TXWTF_STORAGE_S3_ENDPOINT_URL"),
            "access_key": os.environ["TXWTF_STORAGE_S3_ACCESS_KEY"],
            "secret_key": os.environ["TXWTF_STORAGE_S3_SECRET_KEY"],
            "region": os.environ.get("TXWTF_STORAGE_S3_REGION", "us-east-1"),
        }
        return

    # Check if docker is available
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=5)
        if result.returncode != 0:
            pytest.skip("Docker not available")
            yield None
            return
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pytest.skip("Docker not available")
        yield None
        return

    print("\nStarting SeaweedFS container for S3 tests...")
    endpoint_url = _start_seaweedfs_container(SEAWEEDFS_CONTAINER_NAME, TEST_BUCKET)
    if endpoint_url is None:
        pytest.skip("Failed to start SeaweedFS container")
        yield None
        return
    print(f"SeaweedFS ready at {endpoint_url}, bucket {TEST_BUCKET}")

    identity = json.loads(SEAWEEDFS_S3_CONFIG.read_text())["identities"][0]
    credentials = identity["credentials"][0]
    config = {
        "bucket": TEST_BUCKET,
        "endpoint_url": endpoint_url,
        "access_key": credentials["accessKey"],
        "secret_key": credentials["secretKey"],
        "region": "us-east-1",
    }

    yield config

    print(f"\nStopping SeaweedFS container: {SEAWEEDFS_CONTAINER_NAME}")
    _stop_seaweedfs_container(SEAWEEDFS_CONTAINER_NAME)


@pytest_asyncio.fixture
async def s3_backend(
    seaweedfs_docker: Optional[dict],
) -> AsyncGenerator[S3StorageBackend, None]:
    """
    Async fixture that provides an S3StorageBackend connected to SeaweedFS.
    """
    if seaweedfs_docker is None:
        pytest.skip("SeaweedFS not available")
        return

    backend = S3StorageBackend(_s3_config(seaweedfs_docker))
    yield backend
    await backend.close()


def _s3_config(seaweedfs: dict, **pools) -> StorageConfig:
    return StorageConfig(
        backend_type=StorageBackendType.S3,
        s3_bucket=seaweedfs["bucket"],
        s3_endpoint_url=seaweedfs["endpoint_url"],
        s3_access_key=seaweedfs["access_key"],
        s3_secret_key=seaweedfs["secret_key"],
        s3_region=seaweedfs["region"],
        **pools,
    )


# =============================================================================
# Tests
# =============================================================================


@pytest.mark.asyncio
class TestS3StorageBackend:
    """Test S3 storage backend with SeaweedFS."""

    async def test_store_file(self, s3_backend: S3StorageBackend):
        """Test storing a file to S3."""
        test_content = b"Hello, S3 Storage!"
        filename = "test_file.txt"
        mime_type = "text/plain"
        user_id = 1

        result = await s3_backend.store(
            file_data=test_content,
            filename=filename,
            mime_type=mime_type,
            user_id=user_id,
        )

        assert result is not None
        assert isinstance(result, StoredFile)
        assert result.storage_key is not None
        assert result.size == len(test_content)
        assert result.mime_type == mime_type
        assert result.backend_type == StorageBackendType.S3
        assert result.checksum is not None

    async def test_retrieve_file(self, s3_backend: S3StorageBackend):
        """Test retrieving a file from S3."""
        test_content = b"Hello, S3 Retrieve Test!"

        # Store file
        stored = await s3_backend.store(
            file_data=test_content,
            filename="retrieve_test.txt",
            mime_type="text/plain",
            user_id=1,
        )

        # Retrieve file
        retrieved = await s3_backend.retrieve(stored.storage_key)

        assert retrieved == test_content

    async def test_open_reader_ranges(self, s3_backend: S3StorageBackend):
        """open_reader: the size from a HEAD, then ranged GetObjects."""
        test_content = os.urandom(3 * 1024 * 1024 + 17)
        stored = await s3_backend.store(
            file_data=test_content,
            filename="ranged.bin",
            mime_type="application/octet-stream",
            user_id=1,
        )
        reader = await s3_backend.open_reader(stored.storage_key)
        assert reader.size == len(test_content)

        chunks = [c async for c in reader.iter_range(1000, 1999)]
        assert b"".join(chunks) == test_content[1000:2000]
        tail = [c async for c in reader.iter_range(len(test_content) - 10)]
        assert b"".join(tail) == test_content[-10:]
        chunks = [c async for c in reader.iter_range(chunk_size=256 * 1024)]
        assert b"".join(chunks) == test_content
        assert len(chunks) > 1
        assert max(map(len, chunks)) <= 256 * 1024

        empty = await s3_backend.store(
            file_data=b"",
            filename="empty.bin",
            mime_type="application/octet-stream",
            user_id=1,
        )
        reader = await s3_backend.open_reader(empty.storage_key)
        assert reader.size == 0
        assert [c async for c in reader.iter_range()] == []

    async def test_file_exists(self, s3_backend: S3StorageBackend):
        """Test checking if file exists in S3."""
        test_content = b"Exists test content"

        # Store file
        stored = await s3_backend.store(
            file_data=test_content,
            filename="exists_test.txt",
            mime_type="text/plain",
            user_id=1,
        )

        # Check exists
        assert await s3_backend.exists(stored.storage_key) is True

        # Check non-existent
        assert await s3_backend.exists("non/existent/file.txt") is False

    async def test_delete_file(self, s3_backend: S3StorageBackend):
        """Test deleting a file from S3."""
        test_content = b"Delete test content"

        # Store file
        stored = await s3_backend.store(
            file_data=test_content,
            filename="delete_test.txt",
            mime_type="text/plain",
            user_id=1,
        )

        # Verify it exists
        assert await s3_backend.exists(stored.storage_key) is True

        # Delete file
        result = await s3_backend.delete(stored.storage_key)
        assert result is True

        # Verify it's gone
        assert await s3_backend.exists(stored.storage_key) is False

    async def test_get_url(self, s3_backend: S3StorageBackend):
        """Test getting presigned URL for S3 file."""
        test_content = b"URL test content"

        # Store file
        stored = await s3_backend.store(
            file_data=test_content,
            filename="url_test.txt",
            mime_type="text/plain",
            user_id=1,
        )

        # Get URL
        url = await s3_backend.get_url(stored.storage_key)

        assert url is not None
        assert stored.storage_key in url
        # Presigned URLs should contain signature parameters
        assert "X-Amz" in url or "Signature" in url or "localhost" in url

    async def test_store_binary_file(self, s3_backend: S3StorageBackend):
        """Test storing binary content (like an image)."""
        # Create fake binary content
        test_content = bytes([0x89, 0x50, 0x4E, 0x47] + [0x00] * 100)  # PNG-like header

        result = await s3_backend.store(
            file_data=test_content,
            filename="test_image.png",
            mime_type="image/png",
            user_id=1,
        )

        assert result.size == len(test_content)
        assert result.mime_type == "image/png"

        # Retrieve and verify
        retrieved = await s3_backend.retrieve(result.storage_key)
        assert retrieved == test_content

    async def test_store_large_file(self, s3_backend: S3StorageBackend):
        """Test storing a larger file (1MB)."""
        test_content = b"X" * (1024 * 1024)  # 1MB of data

        result = await s3_backend.store(
            file_data=test_content,
            filename="large_file.bin",
            mime_type="application/octet-stream",
            user_id=1,
        )

        assert result.size == len(test_content)

        # Retrieve and verify
        retrieved = await s3_backend.retrieve(result.storage_key)
        assert retrieved == test_content

    async def test_storage_key_format(self, s3_backend: S3StorageBackend):
        """Test that storage keys follow expected format."""
        result = await s3_backend.store(
            file_data=b"Key format test",
            filename="format_test.txt",
            mime_type="text/plain",
            user_id=42,
        )

        # Should contain user_id and date structure
        assert "42" in result.storage_key
        assert "/" in result.storage_key
        assert "format_test.txt" in result.storage_key

    async def test_multiple_files_same_user(self, s3_backend: S3StorageBackend):
        """Test storing multiple files for the same user."""
        user_id = 100
        files = []

        for i in range(5):
            result = await s3_backend.store(
                file_data=f"File {i} content".encode(),
                filename=f"file_{i}.txt",
                mime_type="text/plain",
                user_id=user_id,
            )
            files.append(result)

        # All storage keys should be unique
        keys = [f.storage_key for f in files]
        assert len(keys) == len(set(keys))

        # All files should exist
        for f in files:
            assert await s3_backend.exists(f.storage_key) is True

    async def test_checksum_verification(self, s3_backend: S3StorageBackend):
        """Test that checksum is correctly computed."""
        import hashlib

        test_content = b"Checksum verification content"
        expected_checksum = hashlib.sha256(test_content).hexdigest()

        result = await s3_backend.store(
            file_data=test_content,
            filename="checksum_test.txt",
            mime_type="text/plain",
            user_id=1,
        )

        assert result.checksum == expected_checksum


@pytest.mark.asyncio
class TestS3StorageWithMetadata:
    """Test S3 storage with custom metadata."""

    async def test_store_with_metadata(self, s3_backend: S3StorageBackend):
        """Test storing a file with custom metadata."""
        test_content = b"Metadata test content"
        metadata = {
            "original_name": "my_document.txt",
            "uploaded_by": "test_user",
            "custom_field": "custom_value",
        }

        result = await s3_backend.store(
            file_data=test_content,
            filename="metadata_test.txt",
            mime_type="text/plain",
            user_id=1,
            metadata=metadata,
        )

        assert result is not None
        # File should be stored successfully
        assert await s3_backend.exists(result.storage_key) is True


# Big enough that a stream read one piece and then left alone can't have
# arrived whole: loopback socket buffers and aiohttp's read buffer hold a
# few MB, so the GET keeps its connection until it is read or closed.
LONG_STREAM_SIZE = 32 * 1024 * 1024


async def _hold_streams(backend: S3StorageBackend, key: str, n: int) -> list:
    """``n`` streams of ``key``, each read one piece and left open: a list of
    (the stream, the piece it read)."""
    held = []
    for _ in range(n):
        reader = await backend.open_reader(key)
        stream = reader.iter_range(chunk_size=64 * 1024)
        held.append((stream, await asyncio.wait_for(stream.__anext__(), 30)))
    return held


async def _short_operations(backend: S3StorageBackend) -> None:
    """A PUT, HEADs, a GET into memory and a DELETE."""
    stored = await backend.store(b"small", "small.txt", "text/plain", 1)
    assert await backend.exists(stored.storage_key) is True
    assert await backend.retrieve(stored.storage_key) == b"small"
    assert (await backend.open_reader(stored.storage_key)).size == 5
    assert await backend.delete(stored.storage_key) is True


@pytest.mark.asyncio
class TestS3SharedClients:
    """One long-lived client for short operations and one for streamed GETs,
    whose connections stay checked out for as long as a download runs."""

    async def test_long_streams_do_not_starve_other_operations(
        self, seaweedfs_docker: Optional[dict]
    ):
        """With every streaming connection held, short operations still run,
        and the next stream waits for a connection rather than failing."""
        if seaweedfs_docker is None:
            pytest.skip("SeaweedFS not available")
        backend = S3StorageBackend(
            _s3_config(
                seaweedfs_docker, s3_max_pool_connections=2, s3_max_stream_connections=2
            )
        )
        data = os.urandom(LONG_STREAM_SIZE)
        key = (
            await backend.store(data, "long.bin", "application/octet-stream", 1)
        ).storage_key
        held = []
        try:
            held = await _hold_streams(backend, key, 2)
            await asyncio.wait_for(_short_operations(backend), 30)

            # A third stream: its HEAD runs, its GET waits for a connection...
            third = (await backend.open_reader(key)).iter_range(0, 1023)
            first = asyncio.ensure_future(third.__anext__())
            await asyncio.sleep(1.0)
            assert not first.done()
            # ...and gets one when a held stream is closed.
            await held.pop()[0].aclose()
            piece = await asyncio.wait_for(first, 30)
            rest = [c async for c in third]
            assert piece + b"".join(rest) == data[:1024]
        finally:
            for stream, _ in held:
                await stream.aclose()
            await backend.delete(key)
            await backend.close()

    async def test_more_streams_than_botocores_default_pool(
        self, s3_backend: S3StorageBackend
    ):
        """botocore's pool is 10 connections. With the default pools, 12 long
        streams run at once beside short operations, and all read to the end."""
        data = os.urandom(LONG_STREAM_SIZE)
        key = (
            await s3_backend.store(data, "long.bin", "application/octet-stream", 1)
        ).storage_key
        held = []
        try:
            held = await asyncio.wait_for(_hold_streams(s3_backend, key, 12), 60)
            await asyncio.wait_for(_short_operations(s3_backend), 30)

            async def finish(stream, piece):
                h = hashlib.sha256(piece)
                async for chunk in stream:
                    h.update(chunk)
                return h.hexdigest()

            digests = await asyncio.wait_for(
                asyncio.gather(*(finish(*h) for h in held)), 120
            )
            assert set(digests) == {hashlib.sha256(data).hexdigest()}
        finally:
            for stream, _ in held:
                await stream.aclose()
            await s3_backend.delete(key)

    async def test_one_client_each_across_operations(
        self, s3_backend: S3StorageBackend
    ):
        """Every operation reuses the backend's two clients."""
        await _short_operations(s3_backend)
        ops, streams = await s3_backend._client(), await s3_backend._stream_client()
        stored = await s3_backend.store(b"0123456789", "r.bin", "text/plain", 1)
        reader = await s3_backend.open_reader(stored.storage_key)
        assert b"".join([c async for c in reader.iter_range(2, 5)]) == b"2345"
        await _short_operations(s3_backend)
        assert await s3_backend._client() is ops
        assert await s3_backend._stream_client() is streams
        await s3_backend.delete(stored.storage_key)


@pytest.mark.asyncio
class TestS3ErrorHandling:
    """Test S3 storage error handling."""

    async def test_retrieve_nonexistent_file(self, s3_backend: S3StorageBackend):
        """Test retrieving a file that doesn't exist."""
        with pytest.raises(Exception):  # Could be ClientError or similar
            await s3_backend.retrieve("nonexistent/path/file.txt")

    async def test_open_reader_nonexistent_file(self, s3_backend: S3StorageBackend):
        """A missing key is FileNotFoundError (the content endpoint's 404)."""
        with pytest.raises(FileNotFoundError):
            await s3_backend.open_reader("nonexistent/path/file.txt")

    async def test_delete_nonexistent_file(self, s3_backend: S3StorageBackend):
        """Test deleting a file that doesn't exist (should not raise)."""
        # S3 delete on non-existent key typically succeeds silently
        result = await s3_backend.delete("nonexistent/path/to/delete.txt")
        # May return True or False depending on implementation
        assert isinstance(result, bool)
