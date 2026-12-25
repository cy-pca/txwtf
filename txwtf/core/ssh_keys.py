"""
SSH public keys on a user's profile.

FreeIPA serves a user's keys to every enrolled machine (SSSD's
``sss_ssh_authorizedkeys``), so a key accepted here is a key that logs in
wherever the user has access (docs/roadmap/FREEIPA_INTEGRATION.md, D7). Every
key is parsed before it is stored:

- one key per line, in ``authorized_keys`` form without options
  (``<type> <base64> [comment]``);
- the type inside the blob must match the one written in front of it, and the
  blob must hold exactly that type's fields;
- Ed25519, ECDSA (P-256, P-384, P-521), the FIDO ``sk-`` forms of both, and
  RSA of at least 3072 bits; DSA and short RSA are refused;
- at most :data:`MAX_KEYS_PER_USER` keys per user.

Stored keys are re-rendered from the parsed fields, so what reaches FreeIPA is
never the raw text a user pasted.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import struct
from dataclasses import dataclass
from typing import Optional, Tuple

MAX_KEYS_PER_USER = 10
MIN_RSA_BITS = 3072
MAX_COMMENT_LENGTH = 255
MAX_KEY_TEXT = 16 * 1024

_ECDSA_CURVES = {
    "ecdsa-sha2-nistp256": ("nistp256", 65),
    "ecdsa-sha2-nistp384": ("nistp384", 97),
    "ecdsa-sha2-nistp521": ("nistp521", 133),
}
ALLOWED_TYPES = (
    "ssh-ed25519",
    "sk-ssh-ed25519@openssh.com",
    *_ECDSA_CURVES,
    "sk-ecdsa-sha2-nistp256@openssh.com",
    "ssh-rsa",
)


class SSHKeyError(ValueError):
    """The text is not an SSH public key this system accepts."""


@dataclass(frozen=True)
class ParsedKey:
    key_type: str
    key_data: str
    comment: str
    fingerprint: str
    bits: Optional[int] = None

    @property
    def line(self) -> str:
        """The key in ``authorized_keys`` form."""
        out = f"{self.key_type} {self.key_data}"
        return f"{out} {self.comment}" if self.comment else out


def _read_string(blob: bytes, offset: int) -> Tuple[bytes, int]:
    if offset + 4 > len(blob):
        raise SSHKeyError("the key is truncated")
    (length,) = struct.unpack(">I", blob[offset : offset + 4])
    start = offset + 4
    end = start + length
    if end > len(blob):
        raise SSHKeyError("the key is truncated")
    return blob[start:end], end


def _mpint_bits(raw: bytes) -> int:
    return int.from_bytes(raw, "big").bit_length()


def fingerprint(blob: bytes) -> str:
    """OpenSSH's SHA256 fingerprint (``ssh-keygen -lf``)."""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"SHA256:{digest}"


def _check_blob(key_type: str, blob: bytes) -> Optional[int]:
    inner, offset = _read_string(blob, 0)
    if inner.decode("ascii", "replace") != key_type:
        raise SSHKeyError("the key's type does not match its contents")
    bits: Optional[int] = None
    if key_type in ("ssh-ed25519", "sk-ssh-ed25519@openssh.com"):
        point, offset = _read_string(blob, offset)
        if len(point) != 32:
            raise SSHKeyError("an Ed25519 key is 32 bytes")
        bits = 256
    elif key_type in _ECDSA_CURVES or key_type == "sk-ecdsa-sha2-nistp256@openssh.com":
        curve, size = _ECDSA_CURVES.get(key_type, ("nistp256", 65))
        name, offset = _read_string(blob, offset)
        if name.decode("ascii", "replace") != curve:
            raise SSHKeyError("the key's curve does not match its type")
        point, offset = _read_string(blob, offset)
        if len(point) != size or point[0] != 4:
            raise SSHKeyError("the key's curve point is malformed")
        bits = {"nistp256": 256, "nistp384": 384, "nistp521": 521}[curve]
    elif key_type == "ssh-rsa":
        exponent, offset = _read_string(blob, offset)
        modulus, offset = _read_string(blob, offset)
        if not exponent or not modulus:
            raise SSHKeyError("the RSA key is malformed")
        bits = _mpint_bits(modulus)
        if bits < MIN_RSA_BITS:
            raise SSHKeyError(f"RSA keys must be at least {MIN_RSA_BITS} bits")
    if key_type.startswith("sk-"):
        application, offset = _read_string(blob, offset)
        if not application.startswith(b"ssh:"):
            raise SSHKeyError("a security-key key names an ssh: application")
    if offset != len(blob):
        raise SSHKeyError("the key has trailing data")
    return bits


def parse_public_key(text: str) -> ParsedKey:
    """Parse one public key, or raise :class:`SSHKeyError` saying why not."""
    if not isinstance(text, str):
        raise SSHKeyError("a key is text")
    if len(text) > MAX_KEY_TEXT:
        raise SSHKeyError("the key is too long")
    text = text.strip()
    if not text:
        raise SSHKeyError("the key is empty")
    if "\n" in text or "\r" in text:
        raise SSHKeyError("one key at a time")
    parts = text.split(None, 2)
    if parts[0] not in ALLOWED_TYPES:
        if parts[0] in ("ssh-dss",):
            raise SSHKeyError("DSA keys are not accepted")
        raise SSHKeyError(
            "a key starts with its type ({}); options are not accepted".format(
                ", ".join(ALLOWED_TYPES)
            )
        )
    if len(parts) < 2:
        raise SSHKeyError("the key has no data")
    key_type, key_data = parts[0], parts[1]
    comment = parts[2].strip() if len(parts) > 2 else ""
    if len(comment) > MAX_COMMENT_LENGTH:
        raise SSHKeyError(f"the comment is over {MAX_COMMENT_LENGTH} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in comment):
        raise SSHKeyError("the comment has control characters")
    try:
        blob = base64.b64decode(key_data, validate=True)
    except (binascii.Error, ValueError):
        raise SSHKeyError("the key data is not base64") from None
    bits = _check_blob(key_type, blob)
    return ParsedKey(
        key_type=key_type,
        key_data=base64.b64encode(blob).decode(),
        comment=comment,
        fingerprint=fingerprint(blob),
        bits=bits,
    )
