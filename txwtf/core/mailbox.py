"""Per-user IMAP/SMTP client and connection pool for Mail-in-a-Box mailboxes.

Glues an ``EmailAddress`` row (encrypted MiaB credential) to async IMAP
and SMTP libraries so the rest of the application can talk to a real
mailbox without re-implementing the wire protocols.

The third-party libraries used here:

- ``aioimaplib``     — async IMAP4 client (read ops + flag/move/delete).
- ``aiosmtplib``     — async SMTP client (sending).

``aioimaplib`` is imported lazily so that this module can be imported in
environments where the optional dependency has not been installed
(tests that mock everything still work).
"""

import asyncio
import email
import email.header
import email.message
import email.utils
import logging
import time
from dataclasses import dataclass, field
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - import guarded for optional dep
    import aioimaplib  # type: ignore
except Exception:  # pragma: no cover
    aioimaplib = None  # type: ignore

try:
    import aiosmtplib  # type: ignore
except Exception:  # pragma: no cover
    aiosmtplib = None  # type: ignore

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.mail_crypto import decrypt_password
from txwtf.core.model import EmailAddress

log = logging.getLogger(__name__)


DEFAULT_IMAP_PORT = 993
DEFAULT_SMTP_PORT = 465
DEFAULT_IDLE_TTL_SECONDS = 60.0
DEFAULT_MAX_IDLE_PER_KEY = 5


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class Folder:
    name: str
    flags: List[str] = field(default_factory=list)
    delimiter: str = "/"


@dataclass
class MessageHeader:
    uid: int
    flags: List[str]
    from_: str
    to: str
    cc: str
    subject: str
    date: str
    size: int = 0


@dataclass
class MessagePart:
    content_type: str
    filename: Optional[str]
    content_id: Optional[str]
    size: int
    is_attachment: bool


@dataclass
class ParsedMessage:
    uid: int
    flags: List[str]
    headers: Dict[str, str]
    text_body: Optional[str]
    html_body: Optional[str]
    parts: List[MessagePart]
    raw_size: int


@dataclass
class OutgoingMessage:
    to: List[str]
    subject: str
    body_text: Optional[str] = None
    body_html: Optional[str] = None
    cc: List[str] = field(default_factory=list)
    bcc: List[str] = field(default_factory=list)
    reply_to: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: Optional[str] = None
    attachments: List[Tuple[str, str, bytes]] = field(default_factory=list)
    """Each attachment: (filename, content_type, payload_bytes)."""


# ---------------------------------------------------------------------------
# Credential helpers
# ---------------------------------------------------------------------------


class MailboxError(Exception):
    """Base error for mailbox client failures."""


class MailboxAuthError(MailboxError):
    """Raised when IMAP/SMTP login fails."""


class MailboxNotProvisioned(MailboxError):
    """Raised when an EmailAddress row has no usable MiaB credential."""


async def decrypt_user_credentials(
    session: AsyncSession,
    user_id: int,
    address: str,
) -> Tuple[str, str]:
    """Look up an ``EmailAddress`` row by ``(owner_user_id, email)`` and
    decrypt the stored MiaB password.

    Returns ``(email, password_plain)``. Raises
    :class:`MailboxNotProvisioned` if the row is missing or has no
    encrypted credential.
    """

    stmt = select(EmailAddress).where(
        EmailAddress.email == address,
        EmailAddress.owner_user_id == user_id,
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise MailboxNotProvisioned(f"No EmailAddress for user {user_id} / {address}")
    if not row.miab_password_enc:
        raise MailboxNotProvisioned(
            f"EmailAddress {row.id} has no stored MiaB credential"
        )
    plain = await decrypt_password(session, row.miab_password_enc)
    if not plain:
        raise MailboxNotProvisioned(
            f"Failed to decrypt credential for EmailAddress {row.id}"
        )
    return row.email, plain


# ---------------------------------------------------------------------------
# Header decoding helpers
# ---------------------------------------------------------------------------


def _decode_header(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        decoded = email.header.decode_header(value)
        out: List[str] = []
        for part, enc in decoded:
            if isinstance(part, bytes):
                out.append(part.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(part)
        return "".join(out)
    except Exception:
        return value


def _parse_fetch_header_block(raw: bytes) -> Dict[str, str]:
    """Parse ``BODY[HEADER.FIELDS (...)]`` payload into a dict."""
    try:
        msg = email.message_from_bytes(raw)
    except Exception:
        return {}
    return {k.lower(): _decode_header(v) for k, v in msg.items()}


def _parse_full_message(raw: bytes) -> ParsedMessage:
    msg = email.message_from_bytes(raw)
    headers = {k.lower(): _decode_header(v) for k, v in msg.items()}
    text_body: Optional[str] = None
    html_body: Optional[str] = None
    parts: List[MessagePart] = []
    # Collect inline image parts keyed by their (un-bracketed) Content-ID so
    # we can rewrite ``cid:<id>`` references in the HTML body to inline
    # data: URIs. The reading-pane iframe is sandboxed; data: URIs render
    # but cid: never resolves, so unless we substitute, embedded images
    # appear broken.
    inline_by_cid: Dict[str, tuple] = {}

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = (part.get("Content-Disposition") or "").lower()
            is_attachment = "attachment" in disp or bool(part.get_filename())
            payload = part.get_payload(decode=True) or b""
            size = len(payload)
            if ctype == "text/plain" and not is_attachment and text_body is None:
                charset = part.get_content_charset() or "utf-8"
                try:
                    text_body = payload.decode(charset, errors="replace")
                except Exception:
                    text_body = payload.decode("utf-8", errors="replace")
            elif ctype == "text/html" and not is_attachment and html_body is None:
                charset = part.get_content_charset() or "utf-8"
                try:
                    html_body = payload.decode(charset, errors="replace")
                except Exception:
                    html_body = payload.decode("utf-8", errors="replace")
            cid_raw = part.get("Content-ID")
            if cid_raw and ctype.startswith("image/") and payload:
                # Strip <> brackets if present.
                cid_clean = cid_raw.strip().lstrip("<").rstrip(">").strip()
                if cid_clean:
                    inline_by_cid[cid_clean] = (ctype, payload)
            if is_attachment or part.get_filename():
                parts.append(
                    MessagePart(
                        content_type=ctype,
                        filename=part.get_filename(),
                        content_id=part.get("Content-ID"),
                        size=size,
                        is_attachment=True,
                    )
                )
    else:
        ctype = msg.get_content_type()
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        try:
            decoded = payload.decode(charset, errors="replace")
        except Exception:
            decoded = payload.decode("utf-8", errors="replace")
        if ctype == "text/html":
            html_body = decoded
        else:
            text_body = decoded

    if html_body and inline_by_cid:
        html_body = _inline_cid_images(html_body, inline_by_cid)

    return ParsedMessage(
        uid=0,
        flags=[],
        headers=headers,
        text_body=text_body,
        html_body=html_body,
        parts=parts,
        raw_size=len(raw),
    )


def _inline_cid_images(html: str, inline_by_cid: Dict[str, tuple]) -> str:
    """Replace ``src="cid:..."`` references in ``html`` with inline
    ``data:`` URIs sourced from the message's image parts. Returns the
    rewritten HTML; if no references match, the original is returned
    unchanged.
    """
    import base64 as _b64
    import re as _re

    def _repl(match: "_re.Match[str]") -> str:
        quote = match.group(1)
        cid = match.group(2).strip()
        entry = inline_by_cid.get(cid)
        if entry is None:
            return match.group(0)
        ctype, payload = entry
        encoded = _b64.b64encode(payload).decode("ascii")
        return f"src={quote}data:{ctype};base64,{encoded}{quote}"

    pattern = _re.compile(
        r'src=(["\'])cid:([^"\']+)\1',
        flags=_re.IGNORECASE,
    )
    return pattern.sub(_repl, html)


# ---------------------------------------------------------------------------
# MailboxClient
# ---------------------------------------------------------------------------


class MailboxClient:
    """Thin async wrapper around aioimaplib + aiosmtplib for one mailbox.

    Use as an async context manager so connections are torn down even on
    error::

        async with MailboxClient(addr, pw, server) as mbx:
            folders = await mbx.list_folders()
    """

    def __init__(
        self,
        address: str,
        password: str,
        server: str,
        imap_port: int = DEFAULT_IMAP_PORT,
        smtp_port: int = DEFAULT_SMTP_PORT,
        timeout: float = 30.0,
    ):
        self.address = address
        self.password = password
        self.server = server
        self.imap_port = imap_port
        self.smtp_port = smtp_port
        self.timeout = timeout
        self._imap: Any = None
        self._imap_logged_in = False

    # -- lifecycle ----------------------------------------------------

    async def __aenter__(self) -> "MailboxClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def _ensure_imap(self) -> Any:
        if self._imap is not None and self._imap_logged_in:
            return self._imap
        if aioimaplib is None:
            raise MailboxError(
                "aioimaplib is not installed; install it to use MailboxClient: "
                "pip install 'txwtf[mail]'"
            )
        client = aioimaplib.IMAP4_SSL(
            host=self.server, port=self.imap_port, timeout=self.timeout
        )
        await client.wait_hello_from_server()
        resp = await client.login(self.address, self.password)
        if getattr(resp, "result", None) != "OK":
            raise MailboxAuthError(f"IMAP login failed for {self.address}")
        self._imap = client
        self._imap_logged_in = True
        return client

    async def close(self) -> None:
        if self._imap is not None and self._imap_logged_in:
            try:
                await self._imap.logout()
            except Exception:
                log.debug("imap logout failed", exc_info=True)
        self._imap = None
        self._imap_logged_in = False

    # -- read operations ---------------------------------------------

    async def list_folders(self) -> List[Folder]:
        client = await self._ensure_imap()
        resp = await client.list('""', "*")
        out: List[Folder] = []
        for line in resp.lines if hasattr(resp, "lines") else []:
            text = (
                line.decode("utf-8", errors="replace")
                if isinstance(line, bytes)
                else line
            )
            text = text.strip()
            # Skip the trailing summary line from aioimaplib like
            # ``LIST completed (0.007 + 0.000 + 0.006 secs).``
            if not text.startswith("("):
                continue
            # ``(\HasNoChildren) "/" "INBOX"`` style line
            try:
                _, rest = text.split("(", 1)
                flags_part, rest = rest.split(")", 1)
                flags = flags_part.split()
                rest = rest.strip()
                # delimiter is the next quoted token
                if rest.startswith('"'):
                    end = rest.index('"', 1)
                    delim = rest[1:end]
                    name_part = rest[end + 1 :].strip()
                else:
                    delim, name_part = "/", rest
                name = name_part.strip().strip('"')
                out.append(Folder(name=name, flags=flags, delimiter=delim))
            except Exception:
                continue
        return out

    async def select(self, folder: str) -> int:
        client = await self._ensure_imap()
        resp = await client.select(folder)
        if getattr(resp, "result", None) != "OK":
            raise MailboxError(f"select {folder!r} failed")
        # exists count is in lines like b'42 EXISTS'
        for line in resp.lines:
            text = (
                line.decode("utf-8", errors="replace")
                if isinstance(line, bytes)
                else line
            )
            if text.endswith("EXISTS"):
                try:
                    return int(text.split()[0])
                except Exception:
                    pass
        return 0

    async def list_messages(
        self,
        folder: str,
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
    ) -> Tuple[int, List[MessageHeader]]:
        client = await self._ensure_imap()
        total = await self.select(folder)
        criteria = search or "ALL"
        resp = await client.uid_search(criteria)
        if getattr(resp, "result", None) != "OK":
            return 0, []
        # response line is space-separated uids
        line = resp.lines[0] if resp.lines else b""
        text = (
            line.decode("utf-8", errors="replace") if isinstance(line, bytes) else line
        )
        all_uids = [int(x) for x in text.split() if x.isdigit()]
        all_uids.sort(reverse=True)
        page = all_uids[offset : offset + limit]
        if not page:
            return total, []
        seq = ",".join(str(u) for u in page)
        fetch_resp = await client.uid(
            "fetch",
            seq,
            "(FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE)])",
        )
        headers: List[MessageHeader] = []
        # aioimaplib returns a flat list of lines: header line then payload bytes.
        i = 0
        lines = fetch_resp.lines if getattr(fetch_resp, "lines", None) else []
        while i < len(lines):
            head = lines[i]
            head_text = (
                head.decode("utf-8", errors="replace")
                if isinstance(head, bytes)
                else head
            )
            if "FETCH" in head_text and i + 1 < len(lines):
                payload = lines[i + 1]
                if not isinstance(payload, (bytes, bytearray)):
                    payload = str(payload).encode("utf-8", errors="replace")
                hdrs = _parse_fetch_header_block(bytes(payload))
                uid = _extract_uid(head_text)
                flags = _extract_flags(head_text)
                size = _extract_size(head_text)
                headers.append(
                    MessageHeader(
                        uid=uid,
                        flags=flags,
                        from_=hdrs.get("from", ""),
                        to=hdrs.get("to", ""),
                        cc=hdrs.get("cc", ""),
                        subject=hdrs.get("subject", ""),
                        date=hdrs.get("date", ""),
                        size=size,
                    )
                )
                i += 2
            else:
                i += 1
        return total, headers

    async def get_message(self, folder: str, uid: int) -> ParsedMessage:
        client = await self._ensure_imap()
        await self.select(folder)
        resp = await client.uid("fetch", str(uid), "(FLAGS RFC822)")
        if getattr(resp, "result", None) != "OK" or not resp.lines:
            raise MailboxError(f"fetch uid {uid} failed")
        flags: List[str] = []
        raw: bytes = b""
        for line in resp.lines:
            if isinstance(line, (bytes, bytearray)):
                if (
                    line.startswith(b"From ")
                    or b"\r\n" in line[:200]
                    or len(line) > 200
                ):
                    raw = bytes(line)
                    break
            else:
                text = str(line)
                if "FLAGS" in text:
                    flags = _extract_flags(text)
        # fallback: scan for the longest bytes payload
        if not raw:
            longest = b""
            for line in resp.lines:
                if isinstance(line, (bytes, bytearray)) and len(line) > len(longest):
                    longest = bytes(line)
            raw = longest
        if not flags:
            for line in resp.lines:
                text = (
                    line.decode("utf-8", errors="replace")
                    if isinstance(line, (bytes, bytearray))
                    else str(line)
                )
                if "FLAGS" in text:
                    flags = _extract_flags(text)
                    break
        parsed = _parse_full_message(raw)
        parsed.uid = uid
        parsed.flags = flags
        return parsed

    async def get_attachment_bytes(
        self, folder: str, uid: int, attachment_index: int
    ) -> Tuple[str, str, bytes]:
        """Re-fetch message ``uid`` and return the
        ``(filename, content_type, payload_bytes)`` of the Nth
        attachment.

        Indexing is 0-based and matches the order of
        :attr:`ParsedMessage.parts` (parts that are either marked
        ``Content-Disposition: attachment`` or have a filename).
        Raises :class:`MailboxError` when ``attachment_index`` is out
        of range or the fetch fails.
        """
        client = await self._ensure_imap()
        await self.select(folder)
        resp = await client.uid("fetch", str(uid), "(RFC822)")
        if getattr(resp, "result", None) != "OK" or not resp.lines:
            raise MailboxError(f"fetch uid {uid} failed")
        raw = b""
        for line in resp.lines:
            if isinstance(line, (bytes, bytearray)) and len(line) > len(raw):
                raw = bytes(line)
        if not raw:
            raise MailboxError(f"uid {uid} returned no payload")
        msg = email.message_from_bytes(raw)
        idx = 0
        if msg.is_multipart():
            for part in msg.walk():
                disp = (part.get("Content-Disposition") or "").lower()
                has_name = bool(part.get_filename())
                is_attachment = "attachment" in disp or has_name
                if not (is_attachment or has_name):
                    continue
                if idx == attachment_index:
                    payload = part.get_payload(decode=True) or b""
                    return (
                        part.get_filename() or f"attachment-{idx}",
                        part.get_content_type(),
                        payload,
                    )
                idx += 1
        raise MailboxError(
            f"attachment index {attachment_index} out of range "
            f"(uid={uid}, folder={folder!r})"
        )

    async def mark_seen(self, folder: str, uid: int, seen: bool = True) -> None:
        client = await self._ensure_imap()
        await self.select(folder)
        op = "+FLAGS" if seen else "-FLAGS"
        resp = await client.uid("store", str(uid), op, "(\\Seen)")
        if getattr(resp, "result", None) != "OK":
            raise MailboxError(f"store FLAGS uid {uid} failed")

    async def move(self, folder: str, uid: int, dst: str) -> None:
        client = await self._ensure_imap()
        await self.select(folder)
        # Prefer MOVE extension when available; fall back to copy + delete.
        if hasattr(client, "uid") and "MOVE" in (await self._capabilities(client)):
            resp = await client.uid("move", str(uid), dst)
        else:
            resp = await client.uid("copy", str(uid), dst)
            if getattr(resp, "result", None) == "OK":
                await client.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
                await client.expunge()
        if getattr(resp, "result", None) != "OK":
            raise MailboxError(f"move uid {uid} -> {dst!r} failed")

    async def delete(self, folder: str, uid: int) -> None:
        client = await self._ensure_imap()
        await self.select(folder)
        resp = await client.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
        if getattr(resp, "result", None) != "OK":
            raise MailboxError(f"flag-delete uid {uid} failed")
        await client.expunge()

    async def purge_all_messages(self) -> Dict[str, int]:
        """Delete every message in every folder of this mailbox.

        Used by the user-initiated "reset mailbox" flow: keeps the
        account (and its quota contract) intact, but removes all stored
        mail. Returns a per-folder count of deleted messages. Folders
        that fail to select (e.g. read-only \\Noselect entries) are
        skipped silently.
        """
        client = await self._ensure_imap()
        results: Dict[str, int] = {}
        folders = await self.list_folders()
        for f in folders:
            # \Noselect folders are containers only.
            if any(flag.lower() == "\\noselect" for flag in f.flags):
                continue
            try:
                total = await self.select(f.name)
            except MailboxError:
                continue
            if total <= 0:
                results[f.name] = 0
                continue
            search = await client.uid_search("ALL")
            if getattr(search, "result", None) != "OK":
                results[f.name] = 0
                continue
            line = search.lines[0] if search.lines else b""
            text = (
                line.decode("utf-8", errors="replace")
                if isinstance(line, bytes)
                else line
            )
            uids = [x for x in text.split() if x.isdigit()]
            if not uids:
                results[f.name] = 0
                continue
            seq = ",".join(uids)
            store_resp = await client.uid("store", seq, "+FLAGS", "(\\Deleted)")
            if getattr(store_resp, "result", None) != "OK":
                raise MailboxError(f"reset: flag-delete in {f.name!r} failed")
            await client.expunge()
            results[f.name] = len(uids)
        return results

    # -- export / restore --------------------------------------------

    async def iter_folder_uids(self, folder: str) -> List[int]:
        """Return the UIDs of every message in ``folder``.

        Returns an empty list if the folder is empty or unselectable.
        Raises :class:`MailboxError` only on a hard IMAP failure.
        """
        client = await self._ensure_imap()
        try:
            total = await self.select(folder)
        except MailboxError:
            return []
        if total <= 0:
            return []
        resp = await client.uid_search("ALL")
        if getattr(resp, "result", None) != "OK":
            return []
        line = resp.lines[0] if resp.lines else b""
        text = (
            line.decode("utf-8", errors="replace")
            if isinstance(line, (bytes, bytearray))
            else str(line)
        )
        return [int(x) for x in text.split() if x.isdigit()]

    async def fetch_message_raw(self, folder: str, uid: int) -> Tuple[bytes, List[str]]:
        """Fetch raw RFC822 bytes plus flags for one message.

        Used by the export pipeline; the bytes are written verbatim into
        an mbox-formatted tar entry.
        """
        client = await self._ensure_imap()
        await self.select(folder)
        resp = await client.uid("fetch", str(uid), "(FLAGS BODY.PEEK[])")
        if getattr(resp, "result", None) != "OK" or not resp.lines:
            raise MailboxError(f"fetch uid {uid} failed")
        flags: List[str] = []
        raw: bytes = b""
        longest = b""
        for line in resp.lines:
            if isinstance(line, (bytes, bytearray)):
                if len(line) > len(longest):
                    longest = bytes(line)
            text = (
                line.decode("utf-8", errors="replace")
                if isinstance(line, (bytes, bytearray))
                else str(line)
            )
            if "FLAGS" in text and not flags:
                flags = _extract_flags(text)
        raw = longest
        return raw, flags

    async def ensure_folder(self, folder: str) -> None:
        """CREATE ``folder`` if it does not exist.

        Folders that already exist will return NO from CREATE — we treat
        that as success so callers can use this idempotently before
        APPEND.
        """
        client = await self._ensure_imap()
        try:
            resp = await client.create(folder)
        except Exception as exc:  # pragma: no cover - aioimaplib internals
            raise MailboxError(f"CREATE {folder!r} failed: {exc}")
        # NO is fine when folder already exists.

    async def append_message(
        self,
        folder: str,
        raw: bytes,
        flags: Optional[List[str]] = None,
    ) -> None:
        """APPEND ``raw`` RFC822 bytes into ``folder``.

        Used by the restore pipeline. Creates the destination folder
        if it doesn't already exist.
        """
        client = await self._ensure_imap()
        await self.ensure_folder(folder)
        flag_str = "(" + " ".join(flags) + ")" if flags else None
        try:
            if flag_str:
                resp = await client.append(folder, raw, flags=flag_str)
            else:
                resp = await client.append(folder, raw)
        except TypeError:
            # Some IMAP libs use positional flags
            resp = await client.append(folder, raw)
        if getattr(resp, "result", None) != "OK":
            raise MailboxError(f"APPEND to {folder!r} failed")

    async def _capabilities(self, client: Any) -> List[str]:
        try:
            resp = await client.capability()
            line = resp.lines[0] if resp.lines else b""
            text = (
                line.decode("utf-8", errors="replace")
                if isinstance(line, bytes)
                else line
            )
            return text.upper().split()
        except Exception:
            return []

    # -- send --------------------------------------------------------

    async def send(self, message: OutgoingMessage) -> str:
        if aiosmtplib is None:  # pragma: no cover - dep is installed
            raise MailboxError("aiosmtplib is not installed")
        mime = _build_mime(self.address, message)
        recipients = list(message.to) + list(message.cc) + list(message.bcc)
        await aiosmtplib.send(
            mime,
            sender=self.address,
            recipients=recipients,
            hostname=self.server,
            port=self.smtp_port,
            username=self.address,
            password=self.password,
            use_tls=True,
            timeout=self.timeout,
        )
        # Save a copy to the Sent folder via IMAP APPEND. SMTP itself
        # never writes to Sent; mail clients (Thunderbird, Apple Mail,
        # Outlook, Roundcube) all do this client-side. Mail-in-a-Box
        # (Dovecot) uses the IMAP folder name "Sent" with the
        # ``\Sent`` SPECIAL-USE attribute by default.
        try:
            raw = mime.as_bytes()
            # Most servers expect CRLF line endings inside APPEND
            # literals; normalize to be safe.
            if b"\r\n" not in raw:
                raw = raw.replace(b"\n", b"\r\n")
            await self.append_message("Sent", raw, flags=["\\Seen"])
        except Exception as exc:  # noqa: BLE001
            # Don't fail the send if archiving to Sent breaks — the
            # message has already left the building. Surface a warning
            # so operators can see persistent IMAP issues.
            log.warning(
                "send: APPEND to Sent failed for %s: %s",
                self.address,
                exc,
            )
        return mime["Message-ID"]


# ---------------------------------------------------------------------------
# Header line parsing helpers (small, pure)
# ---------------------------------------------------------------------------


def _extract_uid(line: str) -> int:
    parts = [p.strip("()") for p in line.split()]
    for i, p in enumerate(parts):
        if p.upper() == "UID" and i + 1 < len(parts):
            try:
                return int(parts[i + 1])
            except ValueError:
                continue
    return 0


def _extract_flags(line: str) -> List[str]:
    if "FLAGS" not in line:
        return []
    try:
        after = line.split("FLAGS", 1)[1]
        start = after.index("(")
        end = after.index(")", start + 1)
        return after[start + 1 : end].split()
    except Exception:
        return []


def _extract_size(line: str) -> int:
    parts = [p.strip("()") for p in line.split()]
    for i, p in enumerate(parts):
        if p.upper() == "RFC822.SIZE" and i + 1 < len(parts):
            try:
                return int(parts[i + 1])
            except ValueError:
                continue
    return 0


# ---------------------------------------------------------------------------
# MIME builder
# ---------------------------------------------------------------------------


def _build_mime(sender: str, message: OutgoingMessage) -> email.message.Message:
    if message.body_html and (message.attachments or message.body_text):
        root: email.message.Message = MIMEMultipart("mixed")
        alt = MIMEMultipart("alternative")
        if message.body_text:
            alt.attach(MIMEText(message.body_text, "plain", "utf-8"))
        alt.attach(MIMEText(message.body_html, "html", "utf-8"))
        root.attach(alt)
    elif message.body_html:
        root = MIMEText(message.body_html, "html", "utf-8")
    elif message.attachments:
        root = MIMEMultipart("mixed")
        root.attach(MIMEText(message.body_text or "", "plain", "utf-8"))
    else:
        root = MIMEText(message.body_text or "", "plain", "utf-8")

    for filename, ctype, payload in message.attachments:
        maintype, _, subtype = ctype.partition("/")
        part = MIMEBase(maintype or "application", subtype or "octet-stream")
        part.set_payload(payload)
        encoders.encode_base64(part)
        part.add_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"',
        )
        root.attach(part)  # type: ignore[union-attr]

    root["From"] = sender
    root["To"] = ", ".join(message.to)
    if message.cc:
        root["Cc"] = ", ".join(message.cc)
    if message.reply_to:
        root["Reply-To"] = message.reply_to
    if message.in_reply_to:
        root["In-Reply-To"] = message.in_reply_to
    if message.references:
        root["References"] = message.references
    root["Subject"] = message.subject
    root["Date"] = email.utils.formatdate(localtime=True)
    root["Message-ID"] = email.utils.make_msgid(domain=sender.split("@", 1)[-1])
    return root


# ---------------------------------------------------------------------------
# MailboxConnectionPool
# ---------------------------------------------------------------------------


@dataclass
class _PooledClient:
    client: MailboxClient
    last_used: float


class MailboxConnectionPool:
    """Pool of idle ``MailboxClient`` instances keyed by ``(address, server)``.

    Connections older than ``idle_ttl`` are evicted on the next access.
    Only ``max_idle_per_key`` connections are kept warm per key; extras
    are closed when returned.
    """

    def __init__(
        self,
        idle_ttl: float = DEFAULT_IDLE_TTL_SECONDS,
        max_idle_per_key: int = DEFAULT_MAX_IDLE_PER_KEY,
    ):
        self.idle_ttl = idle_ttl
        self.max_idle_per_key = max_idle_per_key
        self._idle: Dict[Tuple[str, str], List[_PooledClient]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _key(address: str, server: str) -> Tuple[str, str]:
        return (address.lower(), server.lower())

    async def acquire(
        self,
        address: str,
        password: str,
        server: str,
        imap_port: int = DEFAULT_IMAP_PORT,
        smtp_port: int = DEFAULT_SMTP_PORT,
    ) -> MailboxClient:
        key = self._key(address, server)
        now = time.monotonic()
        async with self._lock:
            bucket = self._idle.get(key, [])
            # evict expired
            fresh: List[_PooledClient] = []
            stale: List[_PooledClient] = []
            for entry in bucket:
                if now - entry.last_used > self.idle_ttl:
                    stale.append(entry)
                else:
                    fresh.append(entry)
            self._idle[key] = fresh
            chosen: Optional[_PooledClient] = fresh.pop() if fresh else None
        # close stale outside the lock
        for entry in stale:
            try:
                await entry.client.close()
            except Exception:
                pass
        if chosen is not None:
            return chosen.client
        return MailboxClient(
            address=address,
            password=password,
            server=server,
            imap_port=imap_port,
            smtp_port=smtp_port,
        )

    async def release(self, client: MailboxClient) -> None:
        key = self._key(client.address, client.server)
        async with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self.max_idle_per_key:
                drop = client
            else:
                bucket.append(_PooledClient(client=client, last_used=time.monotonic()))
                drop = None
        if drop is not None:
            try:
                await drop.close()
            except Exception:
                pass

    async def shutdown(self) -> None:
        async with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for entry in bucket:
                try:
                    await entry.client.close()
                except Exception:
                    pass
