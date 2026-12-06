"""Signed URLs for private files served from the ``/uploads`` mount.

The filesystem storage backend serves stored bytes as static files, and
browsers fetch them from ``<img>``/``<video>`` tags that cannot carry a Bearer
token. A private ``UserFile`` (``is_private``: DM attachments, mailbox exports,
owner-only blob storage) is therefore served only with a short-lived signature
in the query string, ``?exp=<unix time>&sig=<hmac>``, bound to its storage key.
The API hands such URLs only to callers it has already authorized for the
file (the owner, a DM participant, a viewer of the post it is attached to),
and the ``/uploads`` mount refuses a private file without a valid signature.
The id-addressed ``/social/files/<id>/content`` endpoint accepts the same
signature, for private files on backends whose own URLs would be public.

Expiry times are rounded up to the next ``_EXPIRY_BUCKET_SECONDS`` so the same
file gets the same URL for a while and the browser cache keeps working.
"""

import hmac
import time
from hashlib import sha256
from typing import Optional

# Set by the API factory (create_app) from its JWT secret.
_SIGNING_KEY: Optional[bytes] = None

SIGNED_URL_TTL_SECONDS = 24 * 3600
_EXPIRY_BUCKET_SECONDS = 3600
_SIG_HEX_LEN = 32


def set_upload_signing_key(secret: Optional[str]) -> None:
    """Derive the URL-signing key from the server secret (``None`` clears it)."""
    global _SIGNING_KEY
    if not secret:
        _SIGNING_KEY = None
        return
    _SIGNING_KEY = (
        hmac.new(secret.encode(), b"txwtf upload urls", sha256).hexdigest().encode()
    )


def _signature(storage_key: str, exp: int) -> str:
    msg = "{}\n{}".format(storage_key, exp).encode()
    return hmac.new(_SIGNING_KEY, msg, sha256).hexdigest()[:_SIG_HEX_LEN]


def sign_storage_key(storage_key: str, now: Optional[float] = None) -> Optional[str]:
    """Return the ``exp=...&sig=...`` query for a storage key, or None when no
    signing key is installed."""
    if _SIGNING_KEY is None or not storage_key:
        return None
    now = time.time() if now is None else now
    exp = int(now) + SIGNED_URL_TTL_SECONDS
    exp = -(-exp // _EXPIRY_BUCKET_SECONDS) * _EXPIRY_BUCKET_SECONDS
    return "exp={}&sig={}".format(exp, _signature(storage_key, exp))


def signature_valid(
    storage_key: str,
    exp: Optional[str],
    sig: Optional[str],
    now: Optional[float] = None,
) -> bool:
    """Whether ``exp``/``sig`` from a request authorize ``storage_key``."""
    if _SIGNING_KEY is None or not storage_key or not exp or not sig:
        return False
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    now = time.time() if now is None else now
    if exp_i < now:
        return False
    return hmac.compare_digest(_signature(storage_key, exp_i), sig)


def upload_url_for(
    url: Optional[str],
    storage_key: Optional[str],
    is_private: bool,
    file_id: Optional[int] = None,
) -> Optional[str]:
    """The URL a client should use for a stored file.

    Signs it when the file is private and the URL is a local path (the
    ``/uploads`` mount). URLs that already carry a query string (S3
    presigned) are returned unchanged.

    A private file's absolute URL without a query (an S3 or SFTP public
    prefix) would let anyone fetch it, for good, so it is never handed out.
    Such a file is served by the app instead, from its id-addressed
    ``/social/files/<id>/content`` with the same signature (None when
    ``file_id`` is not given).
    """
    if not url or not is_private or not storage_key:
        return url
    if "?" in url:
        return url
    query = sign_storage_key(storage_key)
    if not url.startswith("/"):
        if file_id is None:
            return None
        url = "/social/files/{}/content".format(file_id)
    if query is None:
        return url
    return "{}?{}".format(url, query)
