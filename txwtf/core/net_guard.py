"""Reusable SSRF guard for outbound fetches of user-supplied URLs.

Pure standard library plus ``httpx`` (already a project dependency). The guard
protects any code path that fetches a URL a user controls (link previews,
OpenGraph image downloads, chat-bridge attachment downloads, ...) from being
tricked into reaching internal infrastructure -- the classic Server-Side
Request Forgery (SSRF) attack.

Two entry points:

``assert_safe_url(url)``
    Parse the URL, reject disallowed schemes (``file:``, ``gopher:``, ``ftp:``,
    ...), resolve *every* A/AAAA record for the hostname and reject if any
    resolved address is private / loopback / link-local / reserved / multicast
    / unspecified (e.g. ``169.254.169.254`` cloud metadata, ``127.0.0.1``,
    ``10.0.0.0/8``). Returns the parsed URL on success.

``safe_get(url, ...)``
    A size- and time-bounded GET that re-validates the destination on every
    hop. Redirects are disabled by default (``max_redirects=0``); when a caller
    opts into following redirects each ``Location`` is re-validated with
    ``assert_safe_url`` before the next request is issued, closing the
    DNS-rebind-via-redirect hole. The response body is streamed and aborted the
    moment it exceeds ``max_bytes``.

Note on TOCTOU: DNS can in theory resolve to a safe address at validation time
and a blocked one when httpx connects (DNS rebinding). Fully closing that hole
requires pinning the validated IP into the connection, which httpx does not
expose portably. Validating every hop (including redirects) plus the strict
address-class checks here defeats the common SSRF vectors this codebase faces;
callers that need stronger guarantees should additionally run behind an egress
proxy / firewall.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import List, Optional, Sequence, Union
from urllib.parse import urljoin, urlparse

import httpx

__all__ = [
    "NetGuardError",
    "UnsafeURLError",
    "ResponseTooLargeError",
    "assert_safe_url",
    "safe_get",
    "DEFAULT_ALLOWED_SCHEMES",
]

DEFAULT_ALLOWED_SCHEMES = ("http", "https")
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_REDIRECTS = 0

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


class NetGuardError(Exception):
    """Base class for every error raised by the SSRF guard."""


class UnsafeURLError(NetGuardError, ValueError):
    """Raised when a URL is rejected as unsafe to fetch."""


class ResponseTooLargeError(NetGuardError):
    """Raised when a response body exceeds the caller's byte cap."""


def _is_blocked_ip(ip: _IPAddress) -> bool:
    """Return ``True`` for any address class an outbound fetch must not reach."""
    # Unwrap IPv4-mapped IPv6 addresses (e.g. ``::ffff:169.254.169.254``) so a
    # mapped internal address cannot slip past the IPv4 checks.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    # IPv6-only categories not covered by the flags above.
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return True

    return False


def _resolve_addresses(host: str) -> List[_IPAddress]:
    """Resolve ``host`` to every A/AAAA address, or return the literal IP.

    Raises :class:`UnsafeURLError` if the host cannot be resolved.
    """
    # A bare IP literal never touches DNS.
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"could not resolve host {host!r}: {exc}") from exc

    addresses: List[_IPAddress] = []
    for info in infos:
        sockaddr = info[4]
        raw = sockaddr[0]
        try:
            addresses.append(ipaddress.ip_address(raw))
        except ValueError:
            continue

    if not addresses:
        raise UnsafeURLError(f"could not resolve host {host!r}")
    return addresses


def assert_safe_url(
    url: str,
    *,
    allow_schemes: Sequence[str] = DEFAULT_ALLOWED_SCHEMES,
):
    """Validate that ``url`` is safe to fetch, or raise :class:`UnsafeURLError`.

    Checks performed:

    * the scheme is one of ``allow_schemes`` (``http``/``https`` by default),
      blocking ``file:``, ``gopher:``, ``ftp:``, ``data:`` and friends;
    * the URL has a hostname;
    * *every* address the hostname resolves to (all A and AAAA records, or the
      literal IP) is a routable public address -- private, loopback,
      link-local, reserved, multicast and unspecified addresses are rejected.

    Returns the parsed URL (``urllib.parse.ParseResult``) on success.
    """
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {s.lower() for s in allow_schemes}:
        raise UnsafeURLError(f"URL scheme {scheme!r} is not allowed")

    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host")

    # TODO(security): this validates the addresses the host resolves to *now*,
    # but the subsequent connect re-resolves the name — a DNS-rebind attacker can
    # answer with a public IP here and a private IP at connect time (TOCTOU).
    # Fully closing this needs IP pinning (connect to the exact validated IP) or
    # an egress proxy; requires architectural work and is tracked separately.
    for ip in _resolve_addresses(host):
        if _is_blocked_ip(ip):
            raise UnsafeURLError(f"URL host {host!r} resolves to blocked address {ip}")

    return parsed


async def _read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """Stream ``response`` into memory, aborting once ``max_bytes`` is passed."""
    total = 0
    chunks: List[bytes] = []
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(
                f"response body exceeded the {max_bytes} byte limit"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _materialize(response: httpx.Response, content: bytes) -> httpx.Response:
    """Build a fully-read ``httpx.Response`` from a streamed one + its bytes."""
    return httpx.Response(
        status_code=response.status_code,
        headers=response.headers,
        content=content,
        request=response.request,
    )


async def safe_get(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    allow_schemes: Sequence[str] = DEFAULT_ALLOWED_SCHEMES,
    headers: Optional[dict] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> httpx.Response:
    """SSRF-safe GET with a size cap, timeout and per-hop revalidation.

    The destination -- and every redirect target -- is validated with
    :func:`assert_safe_url` before the request is issued. Redirects are followed
    manually so each hop is checked; ``max_redirects=0`` (the default) forbids
    them entirely. The body is streamed and aborted if it exceeds ``max_bytes``.

    Returns a fully-read :class:`httpx.Response` (``.text`` / ``.content`` /
    ``.raise_for_status()`` all work). Raises :class:`UnsafeURLError` for a
    blocked destination or excess redirects and :class:`ResponseTooLargeError`
    when the body is too big.
    """
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    current = url
    try:
        for _ in range(max_redirects + 1):
            assert_safe_url(current, allow_schemes=allow_schemes)
            async with client.stream("GET", current, headers=headers) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        # Malformed redirect with no target; hand it back so the
                        # caller's raise_for_status()/status handling applies.
                        return _materialize(response, b"")
                    current = urljoin(current, location)
                    continue
                content = await _read_capped(response, max_bytes)
                return _materialize(response, content)
    finally:
        if owns_client:
            await client.aclose()

    raise UnsafeURLError(
        f"exceeded the maximum of {max_redirects} redirect(s) fetching {url!r}"
    )
