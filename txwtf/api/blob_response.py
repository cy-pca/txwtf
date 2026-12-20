"""Serving a stored object over HTTP: Range, HEAD and conditional requests.

``blob_response`` answers a GET or HEAD for one stored object (RFC 9110), once
the caller has authorized the request and chosen its headers:

- ``If-None-Match`` naming the object's ETag (weak comparison), or ``*``: 304,
  without touching the storage.
- ``Range: bytes=...`` with one range, on a GET: 206 and ``Content-Range``.
  ``If-Range`` has to match the ETag (strong comparison) for the range to be
  honoured; otherwise, or for a date, the whole object is sent.
- A range that starts at or past the end, or a zero suffix: 416 with
  ``Content-Range: bytes */<size>``.
- A Range header that isn't one byte range (malformed, another unit, or
  several ranges): ignored, so 200 and the whole object. RFC 9110 lets a
  server ignore Range; multipart/byteranges isn't worth it here.
- HEAD: the headers a GET without Range would get, with no body (Range is
  defined for GET only).

Every answer but a 304 carries ``Accept-Ranges: bytes``. Bodies stream from
``StorageBackend.open_reader`` with a correct ``Content-Length``; nothing
reads the whole object into memory (except the backends that only have
``retrieve``).
"""

import logging
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from txwtf.core.storage import BlobReader

logger = logging.getLogger(__name__)

_DIGITS = re.compile(r"[0-9]+")
_ENTITY_TAG = re.compile(r'(W/)?"([^"]*)"')

# What a 304 repeats of the 200's headers (RFC 9110 15.4.5).
_NOT_MODIFIED_HEADERS = ("cache-control", "etag", "expires", "vary", "content-location")


class RangeNotSatisfiable(Exception):
    """A byte range of which no byte exists (416)."""


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int  # inclusive


def parse_range(header: Optional[str], size: int) -> Optional[ByteRange]:
    """The single byte range ``header`` asks for, clamped to ``size``.

    None when there's no range to honour: no header, a malformed one, another
    unit, or more than one range. Raises RangeNotSatisfiable for a valid range
    that starts at or past the end (a zero-length suffix included).
    """
    if not header:
        return None
    unit, eq, ranges = header.partition("=")
    if not eq or unit.strip().lower() != "bytes":
        return None
    specs = [s.strip() for s in ranges.split(",") if s.strip()]
    if len(specs) != 1:
        return None
    first, dash, last = specs[0].partition("-")
    first, last = first.strip(), last.strip()
    if not dash or (first and not _DIGITS.fullmatch(first)):
        return None
    if last and not _DIGITS.fullmatch(last):
        return None
    try:
        if not first:
            if not last:
                return None
            suffix = int(last)
            if suffix == 0 or size == 0:
                raise RangeNotSatisfiable()
            return ByteRange(max(0, size - suffix), size - 1)
        start = int(first)
        end = int(last) if last else None
    except ValueError:  # more digits than int() takes
        return None
    if end is not None and end < start:
        return None
    if start >= size:
        raise RangeNotSatisfiable()
    return ByteRange(start, size - 1 if end is None else min(end, size - 1))


def _entity_tags(header: str) -> List[Tuple[bool, str]]:
    """``(weak, opaque)`` for each entity tag in a list header."""
    return [(bool(w), tag) for w, tag in _ENTITY_TAG.findall(header)]


def none_match(header: Optional[str], etag: Optional[str]) -> bool:
    """Whether ``If-None-Match: header`` matches (so a GET or HEAD gets 304)."""
    if header is None:
        return False
    if header.strip() == "*":
        return True
    return etag is not None and any(tag == etag for _, tag in _entity_tags(header))


def if_range_holds(header: Optional[str], etag: Optional[str]) -> bool:
    """Whether a Range may be honoured under ``If-Range: header``: absent, or
    the current strong ETag. A date never holds (no Last-Modified is sent)."""
    if header is None:
        return True
    tags = _entity_tags(header)
    if len(tags) != 1 or etag is None:
        return False
    weak, tag = tags[0]
    return not weak and tag == etag


async def blob_response(
    request: Request,
    open_reader: Callable[[], Awaitable[BlobReader]],
    *,
    media_type: str,
    headers: Dict[str, str],
    etag: Optional[str] = None,
) -> Response:
    """Answer a GET or HEAD for a stored object, after authorization.

    Args:
        request: The request (its method and Range and conditional headers).
        open_reader: Opens the object (``StorageBackend.open_reader``); called
            only when the answer needs its size or bytes. FileNotFoundError
            becomes 404, any other error 502.
        media_type: The object's Content-Type.
        headers: Headers for every answer (Cache-Control, Content-Disposition,
            ...). ``ETag`` and ``Accept-Ranges`` are added here.
        etag: The object's strong entity tag, unquoted (a content hash), or
            None when it has none.
    """
    headers = dict(headers)
    if etag is not None:
        headers["ETag"] = f'"{etag}"'
    if none_match(request.headers.get("if-none-match"), etag):
        return Response(
            status_code=304,
            headers={
                k: v for k, v in headers.items() if k.lower() in _NOT_MODIFIED_HEADERS
            },
        )
    headers["Accept-Ranges"] = "bytes"

    try:
        reader = await open_reader()
    except FileNotFoundError:
        raise HTTPException(404, "File content not found")
    except Exception as e:
        logger.warning("blob_response: open failed: %s", e)
        raise HTTPException(502, "Failed to retrieve file content")
    size = reader.size

    if request.method == "HEAD":
        await reader.aclose()
        headers["Content-Length"] = str(size)
        return Response(status_code=200, headers=headers, media_type=media_type)

    byte_range = None
    range_header = request.headers.get("range")
    if range_header is not None and if_range_holds(
        request.headers.get("if-range"), etag
    ):
        try:
            byte_range = parse_range(range_header, size)
        except RangeNotSatisfiable:
            await reader.aclose()
            headers.pop("Content-Disposition", None)
            headers["Content-Range"] = f"bytes */{size}"
            return Response(status_code=416, headers=headers)

    if byte_range is None:
        status, start, end, length = 200, 0, None, size
    else:
        status, start, end = 206, byte_range.start, byte_range.end
        length = end - start + 1
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(length)
    # The body releases the reader when it ends; the background task also
    # covers a body that never started (the client went away first).
    return StreamingResponse(
        reader.iter_range(start, end),
        status_code=status,
        headers=headers,
        media_type=media_type,
        background=BackgroundTask(reader.aclose),
    )
