"""
Per-mailbox credential encryption for txwtf <-> Mail-in-a-Box.

We need to store the IMAP/SMTP password for each provisioned mailbox so the
backend can authenticate to MiaB on the user's behalf for webmail. The
plaintext password lives in memory only briefly during provisioning; what
we persist on disk is a Fernet ciphertext prefixed with a key id so we can
rotate keys later without losing access to old rows.

Storage format: ``"v1:<base64-fernet-ciphertext>"``.

The Fernet key is stored under the ``miab/encryption_key`` global setting.
If absent, :func:`get_or_create_key` generates a fresh key on first use.
"""

from __future__ import annotations

from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from txwtf.core import get_setting, set_setting

KEY_VERSION = "v1"
SETTING_PARENT = "miab"
SETTING_KEY_NAME = "encryption_key"


async def get_or_create_key(session) -> bytes:
    """Return the current Fernet key, creating one if missing."""
    # An internal read of a fixed system setting. miab.encryption_key is a
    # secret setting, which caller-facing reads below SettingRead may not see,
    # and the mailbox routes run this under the mailbox owner's session.
    existing = await get_setting(
        session, SETTING_PARENT, SETTING_KEY_NAME, default="", check_ownership=False
    )
    if existing:
        return existing.encode("utf-8")
    new_key = Fernet.generate_key()
    await set_setting(
        session, SETTING_PARENT, SETTING_KEY_NAME, new_key.decode("utf-8")
    )
    return new_key


async def encrypt_password(session, plaintext: str) -> str:
    """Encrypt a plaintext MiaB password for storage."""
    key = await get_or_create_key(session)
    token = Fernet(key).encrypt(plaintext.encode("utf-8"))
    return f"{KEY_VERSION}:{token.decode('utf-8')}"


async def decrypt_password(session, blob: Optional[str]) -> Optional[str]:
    """Decrypt a stored ciphertext back to plaintext. Returns ``None`` on
    bad input rather than raising, since callers typically want to fall
    back to "credential unavailable" UX."""
    if not blob:
        return None
    if ":" not in blob:
        return None
    version, ct = blob.split(":", 1)
    if version != KEY_VERSION:
        return None
    key = await get_or_create_key(session)
    try:
        return Fernet(key).decrypt(ct.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return None
