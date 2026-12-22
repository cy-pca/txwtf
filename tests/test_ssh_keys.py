"""txwtf.core.ssh_keys: which SSH public keys a profile accepts (FREEIPA_INTEGRATION.md, D7)."""

import base64
import hashlib
import struct

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from txwtf.core.ssh_keys import (
    MAX_COMMENT_LENGTH,
    SSHKeyError,
    fingerprint,
    parse_public_key,
)


def _openssh(key) -> str:
    return key.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


def _string(raw: bytes) -> bytes:
    return struct.pack(">I", len(raw)) + raw


def _line(blob: bytes, key_type: str, comment: str = "") -> str:
    out = f"{key_type} {base64.b64encode(blob).decode()}"
    return f"{out} {comment}" if comment else out


def _ed25519_blob(key_type=b"ssh-ed25519", point=b"\x01" * 32, tail=b"") -> bytes:
    return _string(key_type) + _string(point) + tail


@pytest.mark.parametrize(
    "make,bits",
    [
        (lambda: ed25519.Ed25519PrivateKey.generate().public_key(), 256),
        (lambda: ec.generate_private_key(ec.SECP256R1()).public_key(), 256),
        (lambda: ec.generate_private_key(ec.SECP384R1()).public_key(), 384),
        (lambda: ec.generate_private_key(ec.SECP521R1()).public_key(), 521),
        (lambda: rsa.generate_private_key(65537, 3072).public_key(), 3072),
    ],
)
def test_accepts_the_usual_keys(make, bits):
    text = _openssh(make()) + " ada@laptop"
    parsed = parse_public_key("  " + text + "\n")
    assert parsed.bits == bits
    assert parsed.comment == "ada@laptop"
    assert parsed.line == text
    blob = base64.b64decode(text.split()[1])
    expected = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    assert parsed.fingerprint == f"SHA256:{expected}" == fingerprint(blob)


def test_accepts_security_keys():
    sk_ed = _string(b"sk-ssh-ed25519@openssh.com") + _string(b"\x02" * 32)
    sk_ed += _string(b"ssh:")
    assert parse_public_key(_line(sk_ed, "sk-ssh-ed25519@openssh.com")).bits == 256

    point = b"\x04" + b"\x03" * 64
    sk_ec = _string(b"sk-ecdsa-sha2-nistp256@openssh.com") + _string(b"nistp256")
    sk_ec += _string(point) + _string(b"ssh:fido")
    parsed = parse_public_key(_line(sk_ec, "sk-ecdsa-sha2-nistp256@openssh.com", "yk"))
    assert parsed.bits == 256 and parsed.comment == "yk"

    bad_app = _string(b"sk-ssh-ed25519@openssh.com") + _string(b"\x02" * 32)
    bad_app += _string(b"web:")
    with pytest.raises(SSHKeyError, match="application"):
        parse_public_key(_line(bad_app, "sk-ssh-ed25519@openssh.com"))


def test_refuses_short_rsa_and_dsa():
    short = _openssh(rsa.generate_private_key(65537, 2048).public_key())
    with pytest.raises(SSHKeyError, match="3072"):
        parse_public_key(short)
    with pytest.raises(SSHKeyError, match="DSA"):
        parse_public_key("ssh-dss AAAAB3NzaC1kc3MAAACBAP== x")


@pytest.mark.parametrize(
    "text,why",
    [
        ("", "empty"),
        ("   ", "empty"),
        (123, "text"),
        ("ssh-ed25519", "no data"),
        ("ssh-ed25519 not-base64!", "base64"),
        ('command="/bin/sh" ssh-ed25519 AAAA', "options"),
        ("ecdsa-sha2-nistp999 AAAA", "options"),
        (
            _line(_ed25519_blob(), "ssh-ed25519")
            + "\n"
            + _line(_ed25519_blob(), "ssh-ed25519"),
            "one key",
        ),
        (_line(_ed25519_blob(), "ssh-rsa"), "does not match"),
        (_line(_ed25519_blob(point=b"\x01" * 31), "ssh-ed25519"), "32 bytes"),
        (_line(_ed25519_blob(tail=b"\x00"), "ssh-ed25519"), "trailing"),
        (
            _line(_string(b"ssh-ed25519") + b"\x00\x00\x00\x40", "ssh-ed25519"),
            "truncated",
        ),
        (_line(_ed25519_blob(), "ssh-ed25519", "tab\there"), "control"),
        (
            _line(_ed25519_blob(), "ssh-ed25519", "x" * (MAX_COMMENT_LENGTH + 1)),
            "comment",
        ),
        ("ssh-ed25519 " + "A" * 20000, "too long"),
    ],
)
def test_refuses_what_is_not_one_good_key(text, why):
    with pytest.raises(SSHKeyError, match=why):
        parse_public_key(text)


def test_ecdsa_curve_must_match():
    point = b"\x04" + b"\x05" * 64
    blob = _string(b"ecdsa-sha2-nistp256") + _string(b"nistp384") + _string(point)
    with pytest.raises(SSHKeyError, match="curve"):
        parse_public_key(_line(blob, "ecdsa-sha2-nistp256"))
    blob = (
        _string(b"ecdsa-sha2-nistp256") + _string(b"nistp256") + _string(b"\x02" * 65)
    )
    with pytest.raises(SSHKeyError, match="point"):
        parse_public_key(_line(blob, "ecdsa-sha2-nistp256"))


def test_rsa_needs_both_numbers():
    blob = _string(b"ssh-rsa") + _string(b"") + _string(b"\x01" * 400)
    with pytest.raises(SSHKeyError, match="malformed"):
        parse_public_key(_line(blob, "ssh-rsa"))


def test_the_stored_line_is_re_rendered():
    key = _openssh(ed25519.Ed25519PrivateKey.generate().public_key())
    kind, data = key.split()
    # Extra whitespace and a padded comment are normalized away.
    parsed = parse_public_key(f"{kind}   {data}    ops  key ")
    assert parsed.line == f"{kind} {data} ops  key"
