"""
TX.WTF Storage Backend System

This module provides a pluggable storage backend system for file attachments.
Supports filesystem, S3, HTTP, and SFTP storage backends.

Usage:
    from txwtf.core.storage import get_storage_backend, init_storage_backend

    # Initialize with configuration
    await init_storage_backend(StorageConfig(
        backend_type=StorageBackendType.S3,
        s3_bucket="my-bucket",
        s3_region="us-east-1",
        ...
    ))

    # Upload a file
    backend = get_storage_backend()
    stored = await backend.store(file_data, "image.png", "image/png", user_id=1)

    # Get URL for file
    url = await backend.get_url(stored.storage_key)
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    BinaryIO,
    Dict,
    Optional,
    Tuple,
    Union,
)

from txwtf.core.model import StorageBackendType

logger = logging.getLogger(__name__)


# =============================================================================
# Upload safety helpers (decompression-bomb, filename and content sniffing)
# =============================================================================

# Hard cap on the number of pixels PIL will decode. Images larger than this are
# rejected before decode to defend against decompression-bomb DoS (a tiny file
# that expands to gigabytes of pixels in memory).
MAX_IMAGE_PIXELS = 50_000_000  # ~50 megapixels

# Filename extensions a browser may execute as active content. An uploaded
# file must never be stored under a key ending in one of these (stored-XSS
# defense) — the extension is neutralized in ``_sanitize_filename``.
DANGEROUS_UPLOAD_EXTENSIONS = frozenset(
    {
        ".html",
        ".htm",
        ".shtml",
        ".xhtml",
        ".xml",
        ".svg",
        ".svgz",
        ".js",
        ".mjs",
        ".mhtml",
    }
)

# Strong markup signatures that indicate HTML/XML/SVG/script content.
_MARKUP_MARKERS = (
    b"<!doctype",
    b"<html",
    b"<head",
    b"<body",
    b"<svg",
    b"<script",
    b"<?xml",
    b"<iframe",
)


def _open_image_safely(data: bytes):
    """Open image bytes with a hard pixel cap (decompression-bomb defense).

    Sets ``Image.MAX_IMAGE_PIXELS`` and validates the header dimensions before
    any full decode. Raises ``ValueError`` if the image cannot be opened or its
    pixel count exceeds :data:`MAX_IMAGE_PIXELS`, so callers fail closed.
    """
    from PIL import Image

    # Backstop: PIL raises DecompressionBombError once decoding is attempted on
    # an image larger than this. We also check dimensions explicitly below so
    # oversized images are rejected up-front rather than mid-decode.
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        img = Image.open(BytesIO(data))
        width, height = img.size
    except Exception as e:
        raise ValueError(f"Could not open image: {e}")
    if width <= 0 or height <= 0 or (width * height) > MAX_IMAGE_PIXELS:
        raise ValueError(
            f"Image dimensions {width}x{height} exceed the allowed pixel cap"
        )
    return img


def content_looks_like_markup(data: bytes) -> bool:
    """Return True if the leading bytes look like HTML/XML/SVG/script markup.

    Used to reject uploads that could enable stored XSS even when the client
    declares an image/binary content_type. Real images/videos/audio/PDFs never
    begin with ``<`` and are extremely unlikely to contain these markers in
    their header, so false positives on genuine binary media are negligible.
    """
    if not data:
        return False
    # Strip UTF BOMs and leading whitespace a browser would also skip.
    head = data[:2048].lstrip(b"\xef\xbb\xbf\xff\xfe\x00 \t\r\n\x0b\x0c")
    if not head:
        return False
    if head[:1] == b"<":
        return True
    lowered = head.lower()
    return any(marker in lowered for marker in _MARKUP_MARKERS)


def detect_upload_content_type(data: bytes) -> Optional[str]:
    """Best-effort detection of a file's real MIME type from its magic bytes.

    Returns a normalized MIME string for the media types we recognize, or
    ``None`` when the signature is unknown. Used to cross-check the untrusted
    client-declared ``content_type`` so active content (HTML/SVG/JS) cannot be
    smuggled past the MIME allow-list by lying about the type.
    """
    if not data or len(data) < 4:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and len(data) >= 12:
        fourcc = data[8:12]
        if fourcc == b"WEBP":
            return "image/webp"
        if fourcc == b"WAVE":
            return "audio/wav"
        if fourcc == b"AVI ":
            return "video/x-msvideo"
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if data[:4] == b"\x1aE\xdf\xa3":
        return "video/webm"  # Matroska/WebM container
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand[:3] == b"M4A" or brand == b"M4B ":
            return "audio/mp4"
        return "video/mp4"
    return None


# =============================================================================
# Storage Configuration
# =============================================================================


@dataclass
class StorageConfig:
    """Configuration for storage backends."""

    backend_type: StorageBackendType = StorageBackendType.FILESYSTEM

    # Filesystem backend config
    fs_base_path: str = "/var/lib/txwtf/uploads"
    fs_url_prefix: str = "/uploads"
    fs_create_subdirs: bool = True  # Create date-based subdirectories

    # S3 backend config
    s3_bucket: Optional[str] = None
    s3_region: Optional[str] = None
    s3_access_key: Optional[str] = None
    s3_secret_key: Optional[str] = None
    s3_endpoint_url: Optional[str] = None  # S3-compatible services (SeaweedFS, etc.)
    s3_public_url_prefix: Optional[str] = None  # CDN or public URL prefix
    s3_presigned_expiry: int = 3600  # Presigned URL expiry in seconds
    # Connection pools of the backend's two long-lived clients: one for short
    # operations (HEAD, PUT, GET into memory, DELETE), one for streamed reads,
    # which hold a connection until their body ends.
    s3_max_pool_connections: int = 32
    s3_max_stream_connections: int = 100

    # HTTP backend config (read-only, for referencing external content)
    http_allowed_domains: list = field(default_factory=list)
    http_proxy_downloads: bool = False

    # SFTP backend config
    sftp_host: Optional[str] = None
    sftp_port: int = 22
    sftp_username: Optional[str] = None
    sftp_password: Optional[str] = None
    sftp_private_key_path: Optional[str] = None
    sftp_base_path: str = "/uploads"
    sftp_public_url_prefix: Optional[str] = None

    # General settings
    max_file_size: int = 1024 * 1024 * 1024  # 1GB default
    allowed_mime_types: list = field(
        default_factory=lambda: [
            "image/jpeg",
            "image/png",
            "image/gif",
            "image/webp",
            "video/mp4",
            "video/webm",
            "video/quicktime",
            "audio/mpeg",
            "audio/mp3",
            "audio/ogg",
            "audio/wav",
            "audio/x-m4a",
            "audio/m4a",
            "audio/mp4",
            "audio/aac",
            "audio/webm",
            "application/pdf",
            "text/plain",
            "text/markdown",
        ]
    )
    generate_thumbnails: bool = True
    thumbnail_max_size: tuple = (
        800,
        800,
    )  # Max bounding box; aspect ratio is preserved
    thumbnail_threshold: int = 1024 * 1024  # Generate thumbnails for images > 1MB
    thumbnail_quality: int = 85  # JPEG quality for thumbnails

    @classmethod
    def from_env(cls) -> "StorageConfig":
        """Create configuration from environment variables."""
        backend_type_str = os.environ.get("TXWTF_STORAGE_BACKEND", "filesystem").lower()
        backend_type = StorageBackendType(backend_type_str)

        return cls(
            backend_type=backend_type,
            # Filesystem
            fs_base_path=os.environ.get(
                "TXWTF_STORAGE_FS_PATH", "/var/lib/txwtf/uploads"
            ),
            fs_url_prefix=os.environ.get("TXWTF_STORAGE_FS_URL_PREFIX", "/uploads"),
            fs_create_subdirs=os.environ.get("TXWTF_STORAGE_FS_SUBDIRS", "true").lower()
            == "true",
            # S3
            s3_bucket=os.environ.get("TXWTF_STORAGE_S3_BUCKET"),
            s3_region=os.environ.get("TXWTF_STORAGE_S3_REGION"),
            s3_access_key=os.environ.get("TXWTF_STORAGE_S3_ACCESS_KEY"),
            s3_secret_key=os.environ.get("TXWTF_STORAGE_S3_SECRET_KEY"),
            s3_endpoint_url=os.environ.get("TXWTF_STORAGE_S3_ENDPOINT_URL"),
            s3_public_url_prefix=os.environ.get("TXWTF_STORAGE_S3_PUBLIC_URL"),
            s3_presigned_expiry=int(
                os.environ.get("TXWTF_STORAGE_S3_PRESIGNED_EXPIRY", "3600")
            ),
            s3_max_pool_connections=_pool_size_env(
                "TXWTF_STORAGE_S3_MAX_POOL_CONNECTIONS", 32
            ),
            s3_max_stream_connections=_pool_size_env(
                "TXWTF_STORAGE_S3_MAX_STREAM_CONNECTIONS", 100
            ),
            # SFTP
            sftp_host=os.environ.get("TXWTF_STORAGE_SFTP_HOST"),
            sftp_port=int(os.environ.get("TXWTF_STORAGE_SFTP_PORT", "22")),
            sftp_username=os.environ.get("TXWTF_STORAGE_SFTP_USERNAME"),
            sftp_password=os.environ.get("TXWTF_STORAGE_SFTP_PASSWORD"),
            sftp_private_key_path=os.environ.get("TXWTF_STORAGE_SFTP_KEY_PATH"),
            sftp_base_path=os.environ.get("TXWTF_STORAGE_SFTP_BASE_PATH", "/uploads"),
            sftp_public_url_prefix=os.environ.get("TXWTF_STORAGE_SFTP_PUBLIC_URL"),
            # General
            max_file_size=int(
                os.environ.get("TXWTF_STORAGE_MAX_FILE_SIZE", str(1024 * 1024 * 1024))
            ),
        )


def _pool_size_env(name: str, default: int) -> int:
    """A connection pool size from the environment: unset or empty is
    ``default`` (the compose files pass ``${VAR:-}``); otherwise at least 1."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    size = int(raw)
    if size < 1:
        raise ValueError(f"{name} must be at least 1, not {size}")
    return size


def backend_storage_config(setting=None) -> StorageConfig:
    """The storage configuration ``txwtf backend`` runs with.

    ``setting(name, default=...)`` looks a setting up; it defaults to
    python-decouple's ``config`` (the environment, then a ``.env`` file), which
    is what the API reads. The API's startup and the CLI commands that write
    into the same storage (``txwtf copy-emoji-images``) both build their
    configuration here, so a command run beside the server stores files where
    the server serves them from.
    """
    if setting is None:
        from decouple import config as setting

    backend_type = setting("TXWTF_STORAGE_BACKEND", default="filesystem")
    if backend_type != "filesystem":
        # S3/SFTP: read the full backend config (endpoint, bucket,
        # credentials, region, ...) from the environment so a cluster of
        # nodes can share node-agnostic object storage.
        return StorageConfig.from_env()
    return StorageConfig(
        backend_type=StorageBackendType(backend_type),
        fs_base_path=setting("TXWTF_STORAGE_PATH", default="/tmp/txwtf-uploads"),
        fs_url_prefix=setting("TXWTF_STORAGE_URL", default="/uploads"),
        max_file_size=int(
            setting("TXWTF_STORAGE_MAX_SIZE", default=str(50 * 1024 * 1024))
        ),  # 50MB default
    )


# =============================================================================
# Stored File Result
# =============================================================================


@dataclass
class StoredFile:
    """Represents a stored file with metadata."""

    storage_key: str  # Unique key/path in storage
    public_url: Optional[str]  # Public URL if available
    size: int  # File size in bytes
    mime_type: str  # MIME type
    checksum: str  # SHA-256 hash
    backend_type: StorageBackendType  # Which backend stored this
    # Thumbnail/preview info (for large images)
    preview_storage_key: Optional[str] = None
    preview_url: Optional[str] = None


# =============================================================================
# Streaming, ranged reads
# =============================================================================

# The piece a reader yields at a time.
READ_CHUNK_SIZE = 256 * 1024


class BlobReader(ABC):
    """A stored object opened for reading: its size, and its bytes as a stream.

    ``StorageBackend.open_reader`` returns one once it has found the object, so
    a server can answer a HEAD, or check a Range against ``size``, before it
    reads any bytes. ``iter_range`` yields the inclusive byte range
    ``start``..``end`` in pieces of at most ``chunk_size``; only the fallback
    (``BytesReader``) holds the whole object in memory.
    """

    def __init__(self, size: int):
        self.size = size

    def _bounds(self, start: int, end: Optional[int]) -> Tuple[int, int]:
        """``start`` and the last byte to read: ``end``, or the object's last
        byte when ``end`` is None or past it. ``start == size`` is empty."""
        if start < 0 or start > self.size or (end is not None and end < start):
            raise ValueError(f"bad range {start}-{end} of {self.size} bytes")
        last = self.size - 1 if end is None else min(end, self.size - 1)
        return start, last

    @abstractmethod
    def iter_range(
        self,
        start: int = 0,
        end: Optional[int] = None,
        chunk_size: int = READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        """Yield bytes ``start``..``end`` (inclusive; None is the last byte)."""

    async def aclose(self) -> None:
        """Release what the reader still holds. Safe to call more than once;
        a later ``iter_range`` still works."""


class BytesReader(BlobReader):
    """A reader over bytes already in memory: the fallback for backends with
    no ranged read of their own."""

    def __init__(self, data: bytes):
        super().__init__(len(data))
        self._data = data

    async def iter_range(
        self,
        start: int = 0,
        end: Optional[int] = None,
        chunk_size: int = READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        start, last = self._bounds(start, end)
        view = memoryview(self._data)
        for at in range(start, last + 1, chunk_size):
            yield bytes(view[at : min(at + chunk_size, last + 1)])


class FileReader(BlobReader):
    """A file on the local filesystem, read a piece at a time from ``start``."""

    def __init__(self, path: Path, size: int):
        super().__init__(size)
        self._path = path

    async def iter_range(
        self,
        start: int = 0,
        end: Optional[int] = None,
        chunk_size: int = READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        start, last = self._bounds(start, end)
        remaining = last - start + 1
        if remaining <= 0:
            return
        f = await asyncio.to_thread(open, self._path, "rb")
        try:
            await asyncio.to_thread(f.seek, start)
            while remaining > 0:
                chunk = await asyncio.to_thread(f.read, min(chunk_size, remaining))
                if not chunk:
                    logger.warning(
                        "storage: %s ended %d bytes early", self._path, remaining
                    )
                    return
                remaining -= len(chunk)
                yield chunk
        finally:
            f.close()


# =============================================================================
# Abstract Storage Backend
# =============================================================================


class StorageBackend(ABC):
    """
    Abstract base class for storage backends.

    All storage implementations must implement these methods.
    """

    def __init__(self, config: StorageConfig):
        self.config = config

    @property
    @abstractmethod
    def backend_type(self) -> StorageBackendType:
        """Return the backend type."""
        pass

    @abstractmethod
    async def store(
        self,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """
        Store a file and return storage info.

        Args:
            file_data: File content as bytes or file-like object
            filename: Original filename
            mime_type: MIME type of the file
            user_id: ID of the user uploading the file
            metadata: Optional additional metadata

        Returns:
            StoredFile with storage key, URL, and metadata
        """
        pass

    @abstractmethod
    async def retrieve(self, storage_key: str) -> bytes:
        """
        Retrieve file content by storage key.

        Args:
            storage_key: The key returned from store()

        Returns:
            File content as bytes
        """
        pass

    async def open_reader(self, storage_key: str) -> BlobReader:
        """
        Open a stored object for streaming, ranged reads.

        Raises FileNotFoundError when there is no such object. This default
        reads the whole object (``retrieve``) into a ``BytesReader``; backends
        that can read a range without that override it.

        Args:
            storage_key: The key returned from store()

        Returns:
            A BlobReader with the object's size
        """
        return BytesReader(await self.retrieve(storage_key))

    @abstractmethod
    async def delete(self, storage_key: str) -> bool:
        """
        Delete a file from storage.

        Args:
            storage_key: The key returned from store()

        Returns:
            True if deleted, False if not found
        """
        pass

    @abstractmethod
    async def get_url(
        self,
        storage_key: str,
        expires_in: Optional[int] = None,
    ) -> str:
        """
        Get a URL for accessing the file.

        Args:
            storage_key: The key returned from store()
            expires_in: Optional expiry time in seconds (for signed URLs)

        Returns:
            URL for accessing the file
        """
        pass

    @abstractmethod
    async def exists(self, storage_key: str) -> bool:
        """
        Check if a file exists in storage.

        Args:
            storage_key: The key to check

        Returns:
            True if file exists
        """
        pass

    async def update(
        self,
        storage_key: str,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """
        Replace the bytes stored at an EXISTING ``storage_key`` in place.

        Overwriting the same key keeps the object's storage key (and therefore
        its public URL) stable, so a durable artifact — e.g. a bot's memory
        snapshot — can be updated without minting a new id/url.

        This default implementation is a safe fallback for backends that cannot
        overwrite by key: it stores the new bytes under a fresh key and
        best-effort deletes the old one (so the returned key DOES change).
        Backends able to overwrite in place override this to keep the key
        stable.

        Args:
            storage_key: The existing key returned from a prior store().
            file_data: New file content as bytes or file-like object.
            filename: Original filename (used only by the fallback path).
            mime_type: MIME type of the new content.
            user_id: ID of the owning user.
            metadata: Optional additional metadata.

        Returns:
            StoredFile describing the stored bytes.
        """
        data = self._get_data_bytes(file_data)
        stored = await self.store(data, filename, mime_type, user_id, metadata)
        if stored.storage_key != storage_key:
            try:
                await self.delete(storage_key)
            except Exception as e:  # pragma: no cover - backend specific
                logger.warning(
                    f"update: failed to delete superseded key {storage_key}: {e}"
                )
        return stored

    async def close(self) -> None:
        """Release long-lived connections (S3's clients). The backend stays
        usable: the next operation opens what it needs again."""

    def _compute_checksum(self, data: bytes) -> str:
        """Compute SHA-256 checksum of data."""
        return hashlib.sha256(data).hexdigest()

    def _generate_storage_key(
        self,
        filename: str,
        user_id: int,
        use_subdirs: bool = True,
    ) -> str:
        """
        Generate a unique storage key for a file.

        Format: {date}/{user_id}/{uuid}_{filename}
        """
        unique_id = str(uuid.uuid4())[:8]
        safe_filename = self._sanitize_filename(filename)

        if use_subdirs:
            date_str = datetime.now(timezone.utc).strftime("%Y/%m/%d")
            return f"{date_str}/{user_id}/{unique_id}_{safe_filename}"
        else:
            return f"{user_id}/{unique_id}_{safe_filename}"

    def _sanitize_filename(self, filename: str) -> str:
        """Sanitize filename to be safe for storage."""
        # Remove path separators and null bytes
        safe = filename.replace("/", "_").replace("\\", "_").replace("\x00", "")
        # Drop leading/trailing whitespace and dots that could hide the real
        # extension (e.g. "evil.html " or "evil.html.") from downstream checks.
        safe = safe.strip().strip(".") or "upload"
        # Neutralize extensions a browser would execute as active content so the
        # stored key can never end in e.g. .html/.svg/.js (stored-XSS defense).
        _root, ext = os.path.splitext(safe)
        if ext.lower() in DANGEROUS_UPLOAD_EXTENSIONS:
            safe = safe + ".bin"
        # Limit length
        if len(safe) > 200:
            name, ext = os.path.splitext(safe)
            safe = name[: 200 - len(ext)] + ext
        return safe

    def _get_data_bytes(self, file_data: Union[BinaryIO, bytes]) -> bytes:
        """Convert file_data to bytes."""
        if isinstance(file_data, bytes):
            return file_data
        else:
            return file_data.read()

    def _generate_thumbnail(
        self,
        data: bytes,
        mime_type: str,
        max_size: tuple = (800, 800),
        quality: int = 85,
    ) -> Optional[bytes]:
        """
        Generate a thumbnail for an image, preserving aspect ratio.

        The thumbnail will fit within the max_size bounding box while
        maintaining the original aspect ratio.

        Args:
            data: Original image bytes
            mime_type: MIME type of the image
            max_size: Maximum bounding box (width, height) - image will fit within this
            quality: JPEG quality for output (1-100)

        Returns:
            Thumbnail bytes if successful, None if not an image or error
        """
        if not mime_type.startswith("image/"):
            return None

        # Skip GIFs (they can be animated)
        if mime_type == "image/gif":
            return None

        try:
            from PIL import Image

            # Open the image with a pixel cap (decompression-bomb defense).
            # _open_image_safely raises on oversized/undecodable input so the
            # surrounding except fails closed (no thumbnail produced).
            img = _open_image_safely(data)

            # Convert to RGB if necessary (for JPEG output)
            if img.mode in ("RGBA", "P"):
                # Create white background for transparency
                background = Image.new("RGB", img.size, (255, 255, 255))
                if img.mode == "P":
                    img = img.convert("RGBA")
                background.paste(
                    img, mask=img.split()[3] if len(img.split()) > 3 else None
                )
                img = background
            elif img.mode != "RGB":
                img = img.convert("RGB")

            # Calculate new size maintaining aspect ratio
            img.thumbnail(max_size, Image.Resampling.LANCZOS)

            # Save to bytes
            output = BytesIO()
            img.save(output, format="JPEG", quality=quality, optimize=True)
            return output.getvalue()

        except Exception as e:
            logger.warning(f"Failed to generate thumbnail: {e}")
            return None

    def _get_thumbnail_key(self, storage_key: str) -> str:
        """Generate storage key for thumbnail from original key."""
        name, ext = os.path.splitext(storage_key)
        return f"{name}_thumb.jpg"


# =============================================================================
# Image Downsampling
# =============================================================================

# Static raster image types we can safely re-encode/downsample. GIF is
# excluded because it may be animated, and videos are never touched.
DOWNSAMPLE_IMAGE_MIME_TYPES = frozenset(
    {"image/jpeg", "image/jpg", "image/png", "image/webp"}
)

# Default target size for opt-in avatar/image downsampling (512 KB).
DEFAULT_DOWNSAMPLE_TARGET_BYTES = 512 * 1024
DEFAULT_DOWNSAMPLE_MAX_DIMENSION = 1024


def downsample_image(
    data: bytes,
    mime_type: str,
    target_bytes: int = DEFAULT_DOWNSAMPLE_TARGET_BYTES,
    max_dimension: int = DEFAULT_DOWNSAMPLE_MAX_DIMENSION,
) -> "tuple[bytes, str, bool]":
    """
    Optionally shrink a static raster image so it fits under ``target_bytes``.

    Re-encodes the image as JPEG, scaling it down to at most ``max_dimension``
    on its longest side and progressively lowering JPEG quality until the
    encoded result is at or below ``target_bytes``. Animated formats (GIF,
    multi-frame WEBP), videos, and non-images are returned unchanged so that
    animated avatars/backgrounds keep working.

    Args:
        data: Original file bytes.
        mime_type: MIME type of the original file.
        target_bytes: Desired maximum encoded size in bytes.
        max_dimension: Maximum width/height (longest side) in pixels.

    Returns:
        Tuple of ``(output_bytes, output_mime_type, was_downsampled)``. When
        the image is left unchanged, ``was_downsampled`` is ``False`` and the
        original bytes/mime_type are returned.
    """
    normalized = (mime_type or "").lower()
    if normalized not in DOWNSAMPLE_IMAGE_MIME_TYPES:
        return data, mime_type, False

    try:
        from PIL import Image

        # Pixel-capped open (decompression-bomb defense); fails closed by
        # returning the original bytes unchanged on oversized/undecodable input.
        img = _open_image_safely(data)
        img.load()
    except Exception as e:
        logger.warning(f"downsample_image: could not open image: {e}")
        return data, mime_type, False

    # Never flatten an animated image (e.g. multi-frame WEBP).
    if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
        return data, mime_type, False

    longest = max(img.size)
    needs_resize = longest > max_dimension
    # Already small enough and within bounds — nothing to do.
    if not needs_resize and len(data) <= target_bytes:
        return data, mime_type, False

    # Flatten transparency onto white so JPEG output is valid.
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.split()[3] if len(img.split()) > 3 else None)
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    if needs_resize:
        img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

    # Progressively lower quality and, as a last resort, dimensions until the
    # encoded JPEG fits under the target size.
    best: Optional[bytes] = None
    for _ in range(6):
        for quality in (85, 75, 65, 55, 45, 35):
            output = BytesIO()
            img.save(output, format="JPEG", quality=quality, optimize=True)
            encoded = output.getvalue()
            if best is None or len(encoded) < len(best):
                best = encoded
            if len(encoded) <= target_bytes:
                return encoded, "image/jpeg", True
        # Still too big — shrink dimensions by 20% and retry.
        new_w = max(1, int(img.width * 0.8))
        new_h = max(1, int(img.height * 0.8))
        if new_w < 16 or new_h < 16:
            break
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Couldn't reach the target; keep the smallest result if it actually beats
    # the original, otherwise leave the original untouched.
    if best is not None and len(best) < len(data):
        return best, "image/jpeg", True
    return data, mime_type, False


# =============================================================================
# Filesystem Storage Backend
# =============================================================================


class FilesystemStorageBackend(StorageBackend):
    """
    Local filesystem storage backend.

    Stores files in a directory structure on the local filesystem.
    Files are served via the static file handler or reverse proxy.
    """

    @property
    def backend_type(self) -> StorageBackendType:
        return StorageBackendType.FILESYSTEM

    async def store(
        self,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """Store file to local filesystem."""
        data = self._get_data_bytes(file_data)

        # Generate storage key
        storage_key = self._generate_storage_key(
            filename, user_id, self.config.fs_create_subdirs
        )

        # Full path
        full_path = Path(self.config.fs_base_path) / storage_key

        # Create parent directories
        full_path.parent.mkdir(parents=True, exist_ok=True)

        # Write file
        await asyncio.to_thread(full_path.write_bytes, data)

        # Generate URL
        public_url = f"{self.config.fs_url_prefix}/{storage_key}"

        # Generate thumbnail for large images
        preview_storage_key = None
        preview_url = None

        if (
            self.config.generate_thumbnails
            and mime_type.startswith("image/")
            and len(data) > self.config.thumbnail_threshold
        ):

            thumbnail_data = self._generate_thumbnail(
                data,
                mime_type,
                max_size=self.config.thumbnail_max_size,
                quality=self.config.thumbnail_quality,
            )

            if thumbnail_data:
                preview_storage_key = self._get_thumbnail_key(storage_key)
                preview_path = Path(self.config.fs_base_path) / preview_storage_key
                await asyncio.to_thread(preview_path.write_bytes, thumbnail_data)
                preview_url = f"{self.config.fs_url_prefix}/{preview_storage_key}"
                logger.info(
                    f"Generated thumbnail: {preview_storage_key} ({len(thumbnail_data)} bytes)"
                )

        logger.info(f"Stored file to filesystem: {storage_key} ({len(data)} bytes)")

        return StoredFile(
            storage_key=storage_key,
            public_url=public_url,
            size=len(data),
            mime_type=mime_type,
            checksum=self._compute_checksum(data),
            backend_type=self.backend_type,
            preview_storage_key=preview_storage_key,
            preview_url=preview_url,
        )

    async def retrieve(self, storage_key: str) -> bytes:
        """Retrieve file from local filesystem."""
        full_path = Path(self.config.fs_base_path) / storage_key
        if not full_path.exists():
            raise FileNotFoundError(f"File not found: {storage_key}")
        return await asyncio.to_thread(full_path.read_bytes)

    async def open_reader(self, storage_key: str) -> BlobReader:
        """Open a file on the local filesystem for ranged reads."""
        full_path = Path(self.config.fs_base_path) / storage_key
        try:
            st = await asyncio.to_thread(full_path.stat)
        except (FileNotFoundError, NotADirectoryError):
            raise FileNotFoundError(f"File not found: {storage_key}") from None
        if not full_path.is_file():
            raise FileNotFoundError(f"File not found: {storage_key}")
        return FileReader(full_path, st.st_size)

    async def delete(self, storage_key: str) -> bool:
        """Delete file from local filesystem."""
        full_path = Path(self.config.fs_base_path) / storage_key
        if full_path.exists():
            await asyncio.to_thread(full_path.unlink)
            logger.info(f"Deleted file from filesystem: {storage_key}")
            return True
        return False

    async def get_url(
        self,
        storage_key: str,
        expires_in: Optional[int] = None,
    ) -> str:
        """Get URL for filesystem file (no signing needed)."""
        return f"{self.config.fs_url_prefix}/{storage_key}"

    async def exists(self, storage_key: str) -> bool:
        """Check if file exists on filesystem."""
        full_path = Path(self.config.fs_base_path) / storage_key
        return full_path.exists()

    async def update(
        self,
        storage_key: str,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """Overwrite the bytes at an existing key in place (key stays stable)."""
        data = self._get_data_bytes(file_data)

        full_path = Path(self.config.fs_base_path) / storage_key
        full_path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(full_path.write_bytes, data)

        public_url = f"{self.config.fs_url_prefix}/{storage_key}"

        # Refresh the thumbnail so a stale preview never lingers next to updated
        # bytes: regenerate it for large images, otherwise drop any old one.
        preview_storage_key = None
        preview_url = None
        thumb_key = self._get_thumbnail_key(storage_key)
        thumb_path = Path(self.config.fs_base_path) / thumb_key

        if (
            self.config.generate_thumbnails
            and mime_type.startswith("image/")
            and len(data) > self.config.thumbnail_threshold
        ):
            thumbnail_data = self._generate_thumbnail(
                data,
                mime_type,
                max_size=self.config.thumbnail_max_size,
                quality=self.config.thumbnail_quality,
            )
            if thumbnail_data:
                preview_storage_key = thumb_key
                await asyncio.to_thread(thumb_path.write_bytes, thumbnail_data)
                preview_url = f"{self.config.fs_url_prefix}/{thumb_key}"

        if preview_storage_key is None and thumb_path.exists():
            try:
                await asyncio.to_thread(thumb_path.unlink)
            except OSError:  # pragma: no cover - best effort
                pass

        logger.info(f"Updated file on filesystem: {storage_key} ({len(data)} bytes)")

        return StoredFile(
            storage_key=storage_key,
            public_url=public_url,
            size=len(data),
            mime_type=mime_type,
            checksum=self._compute_checksum(data),
            backend_type=self.backend_type,
            preview_storage_key=preview_storage_key,
            preview_url=preview_url,
        )


# =============================================================================
# S3 Storage Backend
# =============================================================================


class _LoopBoundClient:
    """An aiobotocore client kept open on the event loop that opened it.

    aiohttp binds a client's connector to the running loop, so a client can't
    be used from another one. ``get`` opens the client on first use, once
    however many callers ask at the same time, and opens a new one when the
    loop has changed (tests run each on a loop of their own). A client left
    on another loop is dropped: it can't be closed from this one.
    """

    def __init__(self, open_client):
        self._open_client = open_client  # () -> the client's context manager
        self._context = None
        self._client = None
        self._loop = None
        self._lock = None

    async def get(self):
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            if self._client is not None:
                logger.info("storage: event loop changed; opening a new S3 client")
            self._context = self._client = None
            self._loop, self._lock = loop, asyncio.Lock()
        if self._client is None:
            async with self._lock:
                if self._client is None:
                    context = self._open_client()
                    self._client = await context.__aenter__()
                    self._context = context
        return self._client

    async def close(self) -> None:
        context, loop = self._context, self._loop
        self._context = self._client = self._loop = self._lock = None
        if context is not None and loop is asyncio.get_running_loop():
            await context.__aexit__(None, None, None)


class S3StorageBackend(StorageBackend):
    """
    Amazon S3 or S3-compatible storage backend.

    Supports:
    - Amazon S3
    - SeaweedFS
    - DigitalOcean Spaces
    - Cloudflare R2
    - Any S3-compatible service
    """

    def __init__(self, config: StorageConfig):
        super().__init__(config)
        self._session = None
        # Two long-lived clients: a fresh client's first call costs 40-50 ms
        # of CPU (botocore's per-client caches); on an open client an
        # operation costs about 2 ms.
        # Streamed GETs hold a connection until their body ends, so they get
        # a pool of their own and a pool full of downloads never blocks a
        # HEAD, PUT or DELETE.
        self._ops = _LoopBoundClient(
            lambda: self._open_client(config.s3_max_pool_connections)
        )
        self._streams = _LoopBoundClient(
            lambda: self._open_client(config.s3_max_stream_connections)
        )

    @property
    def backend_type(self) -> StorageBackendType:
        return StorageBackendType.S3

    def _open_client(self, max_pool_connections: int):
        """A new S3 client's context manager, for ``_LoopBoundClient``.

        Talks to aiobotocore directly (aioboto3 is a thin wrapper over it whose
        releases pin old aiobotocore/botocore lines). The botocore session is
        created once and reused.
        """
        if self._session is None:
            try:
                from aiobotocore.session import get_session
            except ImportError:
                raise ImportError(
                    "aiobotocore is required for S3 storage. "
                    "Install with: pip install 'txwtf[s3]'"
                )
            self._session = get_session()
        from botocore.config import Config

        return self._session.create_client(
            "s3",
            endpoint_url=self.config.s3_endpoint_url,
            region_name=self.config.s3_region,
            aws_access_key_id=self.config.s3_access_key,
            aws_secret_access_key=self.config.s3_secret_key,
            config=Config(max_pool_connections=max_pool_connections),
        )

    async def _client(self):
        """The client for short operations."""
        return await self._ops.get()

    async def _stream_client(self):
        """The client for streamed GETs (``S3Reader``)."""
        return await self._streams.get()

    async def close(self) -> None:
        """Close both clients and their connections (at app shutdown)."""
        try:
            await self._ops.close()
        finally:
            await self._streams.close()

    async def store(
        self,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """Store file to S3."""
        data = self._get_data_bytes(file_data)
        storage_key = self._generate_storage_key(filename, user_id, True)

        s3 = await self._client()
        await s3.put_object(
            Bucket=self.config.s3_bucket,
            Key=storage_key,
            Body=data,
            ContentType=mime_type,
            Metadata=metadata or {},
        )

        # Generate public URL if configured
        if self.config.s3_public_url_prefix:
            public_url = f"{self.config.s3_public_url_prefix}/{storage_key}"
        else:
            public_url = await self.get_url(storage_key)

        logger.info(f"Stored file to S3: {storage_key} ({len(data)} bytes)")

        return StoredFile(
            storage_key=storage_key,
            public_url=public_url,
            size=len(data),
            mime_type=mime_type,
            checksum=self._compute_checksum(data),
            backend_type=self.backend_type,
        )

    async def retrieve(self, storage_key: str) -> bytes:
        """Retrieve file from S3."""
        s3 = await self._client()
        response = await s3.get_object(
            Bucket=self.config.s3_bucket,
            Key=storage_key,
        )
        return await response["Body"].read()

    async def open_reader(self, storage_key: str) -> BlobReader:
        """Open an S3 object for ranged reads: a HEAD for its size, then a
        ranged GetObject per ``iter_range`` on the streaming client."""
        s3 = await self._client()
        try:
            head = await s3.head_object(
                Bucket=self.config.s3_bucket,
                Key=storage_key,
            )
        except Exception as e:
            if _s3_not_found(e):
                raise FileNotFoundError(f"File not found: {storage_key}") from None
            raise
        return S3Reader(self, storage_key, int(head["ContentLength"]))

    async def delete(self, storage_key: str) -> bool:
        """Delete file from S3."""
        s3 = await self._client()
        try:
            await s3.delete_object(
                Bucket=self.config.s3_bucket,
                Key=storage_key,
            )
            logger.info(f"Deleted file from S3: {storage_key}")
            return True
        except Exception as e:
            logger.error(f"Error deleting from S3: {e}")
            return False

    async def get_url(
        self,
        storage_key: str,
        expires_in: Optional[int] = None,
    ) -> str:
        """Get presigned URL for S3 file."""
        if self.config.s3_public_url_prefix:
            return f"{self.config.s3_public_url_prefix}/{storage_key}"

        expiry = expires_in or self.config.s3_presigned_expiry

        s3 = await self._client()
        return await s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self.config.s3_bucket,
                "Key": storage_key,
            },
            ExpiresIn=expiry,
        )

    async def exists(self, storage_key: str) -> bool:
        """Check if file exists in S3."""
        s3 = await self._client()
        try:
            await s3.head_object(
                Bucket=self.config.s3_bucket,
                Key=storage_key,
            )
            return True
        except Exception:
            return False

    async def update(
        self,
        storage_key: str,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """Overwrite the object at an existing key in place (key stays stable)."""
        data = self._get_data_bytes(file_data)
        s3 = await self._client()
        await s3.put_object(
            Bucket=self.config.s3_bucket,
            Key=storage_key,
            Body=data,
            ContentType=mime_type,
            Metadata=metadata or {},
        )

        if self.config.s3_public_url_prefix:
            public_url = f"{self.config.s3_public_url_prefix}/{storage_key}"
        else:
            public_url = await self.get_url(storage_key)

        logger.info(f"Updated file on S3: {storage_key} ({len(data)} bytes)")

        return StoredFile(
            storage_key=storage_key,
            public_url=public_url,
            size=len(data),
            mime_type=mime_type,
            checksum=self._compute_checksum(data),
            backend_type=self.backend_type,
        )


def _s3_not_found(error: Exception) -> bool:
    """Whether a botocore ClientError says there is no such key."""
    response = getattr(error, "response", None)
    if not isinstance(response, dict):
        return False
    code = str(response.get("Error", {}).get("Code", ""))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in ("404", "NoSuchKey", "NotFound") or status == 404


class S3Reader(BlobReader):
    """An S3 object, streamed by a ranged GetObject (one per ``iter_range``)
    on the backend's streaming client. The GET's connection goes back to that
    client's pool when the body ends or the iteration is closed."""

    def __init__(self, backend: "S3StorageBackend", storage_key: str, size: int):
        super().__init__(size)
        self._backend = backend
        self._key = storage_key

    async def iter_range(
        self,
        start: int = 0,
        end: Optional[int] = None,
        chunk_size: int = READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        start, last = self._bounds(start, end)
        if last < start:
            return
        params = {"Bucket": self._backend.config.s3_bucket, "Key": self._key}
        if start > 0 or last < self.size - 1:
            params["Range"] = f"bytes={start}-{last}"
        s3 = await self._backend._stream_client()
        response = await s3.get_object(**params)
        body = response["Body"]
        try:
            async for chunk in body.iter_chunks(chunk_size):
                yield chunk
        finally:
            body.close()


# =============================================================================
# HTTP Storage Backend (Read-Only Reference)
# =============================================================================


class HTTPStorageBackend(StorageBackend):
    """
    External HTTP URL storage backend.

    This backend is for referencing external content by URL.
    It does not actually store files, but validates and tracks
    references to external URLs.

    Note: store() only validates and stores URL references,
    it does not upload files.
    """

    @property
    def backend_type(self) -> StorageBackendType:
        return StorageBackendType.HTTP

    async def store(
        self,
        file_data: Union[BinaryIO, bytes, str],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """
        Store an HTTP URL reference.

        For HTTP backend, file_data should be the URL string.
        """
        if isinstance(file_data, str):
            url = file_data
        else:
            raise ValueError("HTTP backend expects a URL string, not file data")

        # Validate URL domain
        from urllib.parse import urlparse

        parsed = urlparse(url)

        if self.config.http_allowed_domains:
            if parsed.netloc not in self.config.http_allowed_domains:
                raise ValueError(f"Domain {parsed.netloc} not in allowed domains")

        # Use URL as storage key
        storage_key = url

        # Try to get content length
        size = 0
        try:
            import aiohttp

            async with aiohttp.ClientSession() as session:
                async with session.head(url) as response:
                    size = int(response.headers.get("Content-Length", 0))
        except Exception:
            pass

        logger.info(f"Stored HTTP reference: {url}")

        return StoredFile(
            storage_key=storage_key,
            public_url=url,
            size=size,
            mime_type=mime_type,
            checksum="",  # Cannot compute for external content
            backend_type=self.backend_type,
        )

    async def retrieve(self, storage_key: str) -> bytes:
        """Retrieve content from external URL."""
        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.get(storage_key) as response:
                return await response.read()

    async def delete(self, storage_key: str) -> bool:
        """Cannot delete external content."""
        logger.warning(f"Cannot delete external HTTP content: {storage_key}")
        return False

    async def get_url(
        self,
        storage_key: str,
        expires_in: Optional[int] = None,
    ) -> str:
        """Return the URL directly."""
        return storage_key

    async def exists(self, storage_key: str) -> bool:
        """Check if external URL is accessible."""
        try:
            import aiohttp

            async with aiohttp.ClientSession() as session:
                async with session.head(storage_key) as response:
                    return response.status == 200
        except Exception:
            return False

    async def update(
        self,
        storage_key: str,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """External references are read-only and cannot be updated."""
        raise ValueError("Cannot update read-only external HTTP content")


# =============================================================================
# SFTP Storage Backend
# =============================================================================


class SFTPStorageBackend(StorageBackend):
    """
    SFTP/SSH-based storage backend.

    Stores files on a remote server via SFTP.
    """

    def __init__(self, config: StorageConfig):
        super().__init__(config)
        self._sftp = None

    @property
    def backend_type(self) -> StorageBackendType:
        return StorageBackendType.SFTP

    async def _get_sftp(self):
        """Get or create SFTP connection."""
        if self._sftp is None:
            try:
                import asyncssh
            except ImportError:
                raise ImportError(
                    "asyncssh is required for SFTP storage. "
                    "Install with: pip install 'txwtf[sftp]'"
                )

            connect_args = {
                "host": self.config.sftp_host,
                "port": self.config.sftp_port,
                "username": self.config.sftp_username,
            }

            if self.config.sftp_password:
                connect_args["password"] = self.config.sftp_password
            elif self.config.sftp_private_key_path:
                connect_args["client_keys"] = [self.config.sftp_private_key_path]

            conn = await asyncssh.connect(**connect_args)
            self._sftp = await conn.start_sftp_client()

        return self._sftp

    async def store(
        self,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """Store file via SFTP."""
        data = self._get_data_bytes(file_data)
        storage_key = self._generate_storage_key(filename, user_id, True)

        sftp = await self._get_sftp()

        # Full remote path
        remote_path = f"{self.config.sftp_base_path}/{storage_key}"

        # Create parent directories
        parent_dir = os.path.dirname(remote_path)
        try:
            await sftp.makedirs(parent_dir)
        except Exception:
            pass  # Directory might already exist

        # Write file
        async with sftp.open(remote_path, "wb") as f:
            await f.write(data)

        # Generate public URL if configured
        public_url = None
        if self.config.sftp_public_url_prefix:
            public_url = f"{self.config.sftp_public_url_prefix}/{storage_key}"

        logger.info(f"Stored file via SFTP: {storage_key} ({len(data)} bytes)")

        return StoredFile(
            storage_key=storage_key,
            public_url=public_url,
            size=len(data),
            mime_type=mime_type,
            checksum=self._compute_checksum(data),
            backend_type=self.backend_type,
        )

    async def retrieve(self, storage_key: str) -> bytes:
        """Retrieve file via SFTP."""
        sftp = await self._get_sftp()
        remote_path = f"{self.config.sftp_base_path}/{storage_key}"

        async with sftp.open(remote_path, "rb") as f:
            return await f.read()

    async def delete(self, storage_key: str) -> bool:
        """Delete file via SFTP."""
        sftp = await self._get_sftp()
        remote_path = f"{self.config.sftp_base_path}/{storage_key}"

        try:
            await sftp.remove(remote_path)
            logger.info(f"Deleted file via SFTP: {storage_key}")
            return True
        except Exception as e:
            logger.error(f"Error deleting via SFTP: {e}")
            return False

    async def get_url(
        self,
        storage_key: str,
        expires_in: Optional[int] = None,
    ) -> str:
        """Get URL for SFTP file (if public URL is configured)."""
        if self.config.sftp_public_url_prefix:
            return f"{self.config.sftp_public_url_prefix}/{storage_key}"
        else:
            raise ValueError("No public URL prefix configured for SFTP backend")

    async def exists(self, storage_key: str) -> bool:
        """Check if file exists via SFTP."""
        sftp = await self._get_sftp()
        remote_path = f"{self.config.sftp_base_path}/{storage_key}"

        try:
            await sftp.stat(remote_path)
            return True
        except Exception:
            return False

    async def update(
        self,
        storage_key: str,
        file_data: Union[BinaryIO, bytes],
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> StoredFile:
        """Overwrite the file at an existing key in place (key stays stable)."""
        data = self._get_data_bytes(file_data)
        sftp = await self._get_sftp()
        remote_path = f"{self.config.sftp_base_path}/{storage_key}"

        parent_dir = os.path.dirname(remote_path)
        try:
            await sftp.makedirs(parent_dir)
        except Exception:
            pass  # Directory might already exist

        async with sftp.open(remote_path, "wb") as f:
            await f.write(data)

        public_url = None
        if self.config.sftp_public_url_prefix:
            public_url = f"{self.config.sftp_public_url_prefix}/{storage_key}"

        logger.info(f"Updated file via SFTP: {storage_key} ({len(data)} bytes)")

        return StoredFile(
            storage_key=storage_key,
            public_url=public_url,
            size=len(data),
            mime_type=mime_type,
            checksum=self._compute_checksum(data),
            backend_type=self.backend_type,
        )


# =============================================================================
# Global Storage Backend Instance
# =============================================================================

_storage_backend: Optional[StorageBackend] = None
_storage_config: Optional[StorageConfig] = None


async def init_storage_backend(
    config: Optional[StorageConfig] = None,
) -> StorageBackend:
    """
    Initialize the global storage backend.

    Args:
        config: Storage configuration. If None, will be loaded from environment.

    Returns:
        The initialized storage backend.
    """
    global _storage_backend, _storage_config

    if config is None:
        config = StorageConfig.from_env()

    if _storage_backend is not None:
        # Initialized again without a shutdown: don't leave the old
        # backend's clients open.
        await _storage_backend.close()

    _storage_config = config

    if config.backend_type == StorageBackendType.FILESYSTEM:
        _storage_backend = FilesystemStorageBackend(config)
    elif config.backend_type == StorageBackendType.S3:
        _storage_backend = S3StorageBackend(config)
    elif config.backend_type == StorageBackendType.HTTP:
        _storage_backend = HTTPStorageBackend(config)
    elif config.backend_type == StorageBackendType.SFTP:
        _storage_backend = SFTPStorageBackend(config)
    else:
        raise ValueError(f"Unknown backend type: {config.backend_type}")

    logger.info(f"Initialized storage backend: {config.backend_type.value}")

    return _storage_backend


def get_storage_backend() -> StorageBackend:
    """
    Get the global storage backend instance.

    Raises:
        RuntimeError: If backend not initialized.
    """
    if _storage_backend is None:
        raise RuntimeError(
            "Storage backend not initialized. Call init_storage_backend() first."
        )
    return _storage_backend


def get_storage_config() -> StorageConfig:
    """
    Get the global storage configuration.

    Raises:
        RuntimeError: If not initialized.
    """
    if _storage_config is None:
        raise RuntimeError(
            "Storage backend not initialized. Call init_storage_backend() first."
        )
    return _storage_config


async def shutdown_storage_backend():
    """Shutdown and cleanup storage backend."""
    global _storage_backend, _storage_config

    if _storage_backend is not None:
        # Cleanup any connections if needed
        if isinstance(_storage_backend, SFTPStorageBackend) and _storage_backend._sftp:
            _storage_backend._sftp = None
        try:
            await _storage_backend.close()
        except Exception:
            logger.exception("storage: closing the backend failed")

        logger.info("Storage backend shutdown complete")

    _storage_backend = None
    _storage_config = None
