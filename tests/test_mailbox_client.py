"""Unit tests for :mod:`txwtf.core.mailbox`.

Connection-level operations are tested with a fake ``aioimaplib.IMAP4_SSL``
class injected via monkeypatch — the production code never opens a real
socket here. The optional live integration test that talks to MiaB is
gated on ``MIAB_INTEGRATION_PASSWORD`` and is skipped by default.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pytest

from txwtf.core import gen_user, register_user
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.mail_crypto import encrypt_password
from txwtf.core import mailbox as mailbox_mod
from txwtf.core.mailbox import (
    MailboxClient,
    MailboxConnectionPool,
    MailboxAuthError,
    MailboxError,
    MailboxNotProvisioned,
    OutgoingMessage,
    _build_mime,
    _decode_header,
    _extract_flags,
    _extract_size,
    _extract_uid,
    _parse_fetch_header_block,
    _parse_full_message,
    decrypt_user_credentials,
)
from txwtf.core.model import EmailAddress, EmailAddressType, MailboxStatus

# ---------------------------------------------------------------------------
# DB helpers (mirrors tests/test_admin_mail.py)
# ---------------------------------------------------------------------------


async def _new_engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    return eng


async def _make_user(session):
    fake = gen_user()
    return await register_user(
        session,
        fake.username,
        fake.password,
        fake.password,
        fake.name,
        fake.email,
        add_user_to_default_group=False,
    )


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_extract_uid_handles_simple_and_parenthesised():
    assert _extract_uid("123 FETCH (UID 42 FLAGS (\\Seen))") == 42
    assert _extract_uid("uid 7") == 7
    assert _extract_uid("no uid here") == 0


def test_extract_flags_pulls_flags_block():
    line = "12 FETCH (UID 4 FLAGS (\\Seen \\Answered) RFC822.SIZE 100)"
    assert _extract_flags(line) == ["\\Seen", "\\Answered"]
    assert _extract_flags("nothing") == []


def test_extract_size_reads_rfc822_size():
    line = "1 FETCH (RFC822.SIZE 4242 UID 9)"
    assert _extract_size(line) == 4242
    assert _extract_size("nope") == 0


def test_decode_header_decodes_encoded_words():
    raw = "=?utf-8?b?SGVsbG8gV29ybGQ=?="
    assert _decode_header(raw) == "Hello World"
    assert _decode_header(None) == ""
    assert _decode_header("plain") == "plain"


def test_parse_fetch_header_block_returns_dict():
    raw = (
        b"From: sender@example.test\r\n"
        b"To: rcpt@example.test\r\n"
        b"Subject: Hi\r\n"
        b"Date: Mon, 01 Jan 2026 00:00:00 +0000\r\n"
        b"\r\n"
    )
    parsed = _parse_fetch_header_block(raw)
    assert parsed["from"] == "sender@example.test"
    assert parsed["to"] == "rcpt@example.test"
    assert parsed["subject"] == "Hi"


def test_parse_full_message_text_and_html():
    raw = (
        b"From: a@b.test\r\nTo: c@d.test\r\nSubject: t\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=BOUND\r\n\r\n"
        b"--BOUND\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nhello plain\r\n"
        b"--BOUND\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<b>hi</b>\r\n"
        b"--BOUND--\r\n"
    )
    parsed = _parse_full_message(raw)
    assert parsed.text_body and parsed.text_body.strip() == "hello plain"
    assert parsed.html_body and "<b>hi</b>" in parsed.html_body


def test_parse_full_message_inlines_cid_images_as_data_uris():
    """An HTML body referencing an inline image via ``cid:foo`` must
    have its src rewritten to a ``data:`` URI so it renders inside the
    sandboxed reading-pane iframe (where ``cid:`` cannot resolve).
    """
    raw = (
        b"From: a@b.test\r\nTo: c@d.test\r\nSubject: t\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/related; boundary=BOUND\r\n\r\n"
        b"--BOUND\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b'<p>hello</p><img src="cid:logo.png@x"/>\r\n'
        b"--BOUND\r\nContent-Type: image/png\r\nContent-ID: <logo.png@x>\r\n"
        b"Content-Transfer-Encoding: base64\r\nContent-Disposition: inline\r\n\r\n"
        b"aGVsbG8=\r\n"
        b"--BOUND--\r\n"
    )
    parsed = _parse_full_message(raw)
    assert parsed.html_body is not None
    assert "cid:logo.png@x" not in parsed.html_body
    assert "data:image/png;base64,aGVsbG8=" in parsed.html_body


def test_build_mime_includes_required_headers_and_attachment():
    msg = OutgoingMessage(
        to=["dest@example.test"],
        subject="Subj",
        body_text="body",
        attachments=[("note.txt", "text/plain", b"abc")],
    )
    built = _build_mime("me@example.test", msg)
    assert built["From"] == "me@example.test"
    assert built["To"] == "dest@example.test"
    assert built["Subject"] == "Subj"
    assert built["Message-ID"]
    # has at least 2 parts: text and attachment
    parts = list(built.walk())
    assert any((p.get_filename() == "note.txt") for p in parts)


# ---------------------------------------------------------------------------
# decrypt_user_credentials
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decrypt_user_credentials_round_trip():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        blob = await encrypt_password(session, "imap-pw-1")
        row = EmailAddress(
            email="alice@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
            miab_password_enc=blob,
        )
        session.add(row)
        await session.commit()
    async with get_session(eng) as session:
        addr, pw = await decrypt_user_credentials(session, user.id, "alice@tx.wtf")
    assert addr == "alice@tx.wtf"
    assert pw == "imap-pw-1"


@pytest.mark.asyncio
async def test_decrypt_user_credentials_missing_row():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with pytest.raises(MailboxNotProvisioned):
            await decrypt_user_credentials(session, user.id, "ghost@tx.wtf")


@pytest.mark.asyncio
async def test_decrypt_user_credentials_no_password():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        row = EmailAddress(
            email="alias@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ALIAS,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
            miab_password_enc=None,
        )
        session.add(row)
        await session.commit()
    async with get_session(eng) as session:
        with pytest.raises(MailboxNotProvisioned):
            await decrypt_user_credentials(session, user.id, "alias@tx.wtf")


# ---------------------------------------------------------------------------
# MailboxClient with fake IMAP backend
# ---------------------------------------------------------------------------


@dataclass
class _FakeResp:
    result: str = "OK"
    lines: List[Any] = field(default_factory=list)


class FakeIMAP:
    """Just enough of aioimaplib.IMAP4_SSL to satisfy MailboxClient."""

    instances: List["FakeIMAP"] = []

    def __init__(self, host, port, timeout=30.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.calls: List[Tuple[Any, ...]] = []
        self.logged_in = False
        self.logged_out = False
        self.expunged = False
        self._login_ok = True
        self._scripts: Dict[str, _FakeResp] = {}
        FakeIMAP.instances.append(self)

    def script(self, name: str, resp: _FakeResp) -> None:
        self._scripts[name] = resp

    async def wait_hello_from_server(self):
        self.calls.append(("hello",))

    async def login(self, user, pw):
        self.calls.append(("login", user, pw))
        if not self._login_ok:
            return _FakeResp(result="NO")
        self.logged_in = True
        return _FakeResp(result="OK")

    async def logout(self):
        self.calls.append(("logout",))
        self.logged_out = True
        return _FakeResp(result="OK")

    async def list(self, ref, pattern):
        self.calls.append(("list", ref, pattern))
        return self._scripts.get(
            "list",
            _FakeResp(
                lines=[
                    b'(\\HasNoChildren) "/" "INBOX"',
                    b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
                ]
            ),
        )

    async def select(self, folder):
        self.calls.append(("select", folder))
        return self._scripts.get("select", _FakeResp(lines=[b"3 EXISTS", b"0 RECENT"]))

    async def uid(self, *args):
        self.calls.append(("uid",) + tuple(args))
        return self._scripts.get(f"uid_{args[0]}", _FakeResp(lines=[b""]))

    async def uid_search(self, criteria):
        self.calls.append(("uid_search", criteria))
        return self._scripts.get("uid_search", _FakeResp(lines=[b""]))

    async def expunge(self):
        self.calls.append(("expunge",))
        self.expunged = True
        return _FakeResp(result="OK")

    async def capability(self):
        return _FakeResp(lines=[b"IMAP4rev1 UIDPLUS"])


@pytest.fixture
def fake_imap(monkeypatch):
    FakeIMAP.instances.clear()

    class _Mod:
        IMAP4_SSL = FakeIMAP

    monkeypatch.setattr(mailbox_mod, "aioimaplib", _Mod)
    return FakeIMAP


@pytest.mark.asyncio
async def test_mailbox_client_login_failure_raises(fake_imap):
    client = MailboxClient("u@tx.wtf", "bad", "mx.tx.wtf")

    # Pre-create the IMAP instance to set login_ok=False
    async def _bad_login():
        async with client as c:
            await c.list_folders()

    # Patch FakeIMAP so first instance fails login
    original = fake_imap.__init__

    def _patched(self, host, port, timeout=30.0):
        original(self, host, port, timeout)
        self._login_ok = False

    fake_imap.__init__ = _patched
    try:
        with pytest.raises(MailboxAuthError):
            await _bad_login()
    finally:
        fake_imap.__init__ = original


@pytest.mark.asyncio
async def test_mailbox_client_list_folders(fake_imap):
    async with MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf") as c:
        folders = await c.list_folders()
    assert [f.name for f in folders] == ["INBOX", "Drafts"]
    assert "\\HasNoChildren" in folders[0].flags


@pytest.mark.asyncio
async def test_mailbox_client_list_messages_paginates(fake_imap):
    client = MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf")
    async with client as c:
        await c._ensure_imap()
        imap = fake_imap.instances[-1]
        imap.script("uid_search", _FakeResp(lines=[b"1 2 3 4 5"]))
        # FETCH returns one (header line, payload bytes) pair per uid
        header_payload = (
            b"From: a@b.test\r\nTo: c@d.test\r\nCc:\r\nSubject: hi\r\n"
            b"Date: Mon, 1 Jan 2026 00:00:00 +0000\r\n\r\n"
        )
        imap.script(
            "uid_fetch",
            _FakeResp(
                lines=[
                    b"1 FETCH (UID 5 FLAGS (\\Seen) RFC822.SIZE 100 BODY[HEADER.FIELDS (FROM TO CC SUBJECT DATE)] {N}",
                    header_payload,
                    b"2 FETCH (UID 4 FLAGS () RFC822.SIZE 200 BODY[HEADER.FIELDS (FROM TO CC SUBJECT DATE)] {N}",
                    header_payload,
                ]
            ),
        )
        total, headers = await c.list_messages("INBOX", limit=2, offset=0)
    assert total == 3
    assert len(headers) == 2
    assert headers[0].uid == 5
    assert headers[0].flags == ["\\Seen"]
    assert headers[0].size == 100
    assert headers[0].subject == "hi"
    assert headers[1].uid == 4


@pytest.mark.asyncio
async def test_mailbox_client_get_message(fake_imap):
    raw = (
        b"From: a@b.test\r\nTo: c@d.test\r\nSubject: t\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nhello body\r\n"
    )
    async with MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf") as c:
        await c._ensure_imap()
        imap = fake_imap.instances[-1]
        imap.script(
            "uid_fetch",
            _FakeResp(
                lines=[
                    b"1 FETCH (UID 7 FLAGS (\\Seen) RFC822 {N}",
                    raw,
                ]
            ),
        )
        msg = await c.get_message("INBOX", 7)
    assert msg.uid == 7
    assert msg.flags == ["\\Seen"]
    assert msg.text_body and "hello body" in msg.text_body


@pytest.mark.asyncio
async def test_mailbox_client_get_attachment_bytes(fake_imap):
    """get_attachment_bytes walks the message and returns the Nth
    attachment's (filename, content_type, bytes) using the same filter
    as ``_parse_full_message`` so the index lines up with the parts
    list the client already sees."""
    raw = (
        b"From: a@b.test\r\nTo: c@d.test\r\nSubject: with attach\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="=BND="\r\n\r\n'
        b"--=BND=\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nhi\r\n"
        b"--=BND=\r\n"
        b'Content-Type: application/pdf; name="report.pdf"\r\n'
        b'Content-Disposition: attachment; filename="report.pdf"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        b"SGVsbG8gd29ybGQ=\r\n"
        b"--=BND=\r\n"
        b'Content-Type: image/png; name="logo.png"\r\n'
        b'Content-Disposition: attachment; filename="logo.png"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        b"AAEC\r\n"
        b"--=BND=--\r\n"
    )
    async with MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf") as c:
        await c._ensure_imap()
        imap = fake_imap.instances[-1]
        imap.script(
            "uid_fetch",
            _FakeResp(
                lines=[
                    b"1 FETCH (UID 9 RFC822 {N}",
                    raw,
                ]
            ),
        )
        fname, ctype, payload = await c.get_attachment_bytes("INBOX", 9, 0)
    assert fname == "report.pdf"
    assert ctype == "application/pdf"
    assert payload == b"Hello world"


@pytest.mark.asyncio
async def test_mailbox_client_get_attachment_bytes_out_of_range(fake_imap):
    raw = (
        b"From: a@b.test\r\nTo: c@d.test\r\nSubject: plain\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    )
    async with MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf") as c:
        await c._ensure_imap()
        imap = fake_imap.instances[-1]
        imap.script(
            "uid_fetch",
            _FakeResp(
                lines=[
                    b"1 FETCH (UID 1 RFC822 {N}",
                    raw,
                ]
            ),
        )
        with pytest.raises(MailboxError):
            await c.get_attachment_bytes("INBOX", 1, 0)


@pytest.mark.asyncio
async def test_mailbox_client_mark_seen_and_delete(fake_imap):
    async with MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf") as c:
        await c.mark_seen("INBOX", 5, seen=True)
        await c.delete("INBOX", 5)
    imap = fake_imap.instances[-1]
    ops = [call for call in imap.calls if call[0] == "uid"]
    # Two uid-store calls (mark_seen, delete) plus expunge
    assert ("uid", "store", "5", "+FLAGS", "(\\Seen)") in ops
    assert ("uid", "store", "5", "+FLAGS", "(\\Deleted)") in ops
    assert imap.expunged is True


@pytest.mark.asyncio
async def test_mailbox_client_purge_all_messages(fake_imap):
    async with MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf") as c:
        await c._ensure_imap()
        imap = fake_imap.instances[-1]
        # 2 selectable folders + one \Noselect container that must be
        # skipped.
        imap.script(
            "list",
            _FakeResp(
                lines=[
                    b'(\\HasNoChildren) "/" "INBOX"',
                    b'(\\HasNoChildren) "/" "Drafts"',
                    b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
                ]
            ),
        )

        select_responses = iter(
            [
                _FakeResp(lines=[b"3 EXISTS"]),
                _FakeResp(lines=[b"0 EXISTS"]),
            ]
        )
        original_select = imap.select

        async def _scripted_select(folder):
            await original_select(folder)
            try:
                return next(select_responses)
            except StopIteration:
                return _FakeResp(lines=[b"0 EXISTS"])

        imap.select = _scripted_select

        search_responses = iter([_FakeResp(lines=[b"1 2 3"])])
        original_search = imap.uid_search

        async def _scripted_search(criteria):
            await original_search(criteria)
            try:
                return next(search_responses)
            except StopIteration:
                return _FakeResp(lines=[b""])

        imap.uid_search = _scripted_search

        # uid("store", ...) needs to return OK so the call doesn't raise.
        original_uid = imap.uid

        async def _scripted_uid(*args):
            await original_uid(*args)
            return _FakeResp(result="OK", lines=[b""])

        imap.uid = _scripted_uid

        result = await c.purge_all_messages()

    assert result == {"INBOX": 3, "Drafts": 0}
    selected = [call[1] for call in imap.calls if call[0] == "select"]
    assert "[Gmail]" not in selected
    store_calls = [
        call
        for call in imap.calls
        if call[0] == "uid"
        and len(call) >= 5
        and call[1] == "store"
        and call[3] == "+FLAGS"
        and call[4] == "(\\Deleted)"
    ]
    assert ("uid", "store", "1,2,3", "+FLAGS", "(\\Deleted)") in store_calls
    assert imap.expunged is True


@pytest.mark.asyncio
async def test_mailbox_client_logs_out_on_close(fake_imap):
    client = MailboxClient("u@tx.wtf", "pw", "mx.tx.wtf")
    async with client as c:
        await c._ensure_imap()
    imap = fake_imap.instances[-1]
    assert imap.logged_out is True


# ---------------------------------------------------------------------------
# MailboxConnectionPool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pool_reuses_released_clients():
    pool = MailboxConnectionPool(idle_ttl=60.0, max_idle_per_key=2)
    c1 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    await pool.release(c1)
    c2 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    assert c2 is c1


@pytest.mark.asyncio
async def test_pool_evicts_after_ttl(monkeypatch):
    pool = MailboxConnectionPool(idle_ttl=0.05, max_idle_per_key=2)
    c1 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    await pool.release(c1)
    await asyncio.sleep(0.1)
    c2 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    assert c2 is not c1


@pytest.mark.asyncio
async def test_pool_caps_idle_per_key():
    pool = MailboxConnectionPool(idle_ttl=60.0, max_idle_per_key=1)
    c1 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    c2 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    await pool.release(c1)
    await pool.release(c2)  # this one should be dropped, bucket already full
    bucket = pool._idle[("u@tx.wtf", "mx.tx.wtf")]
    assert len(bucket) == 1


@pytest.mark.asyncio
async def test_pool_shutdown_clears_bucket():
    pool = MailboxConnectionPool()
    c1 = await pool.acquire("u@tx.wtf", "pw", "mx.tx.wtf")
    await pool.release(c1)
    await pool.shutdown()
    assert pool._idle == {}


# ---------------------------------------------------------------------------
# Optional live integration test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not os.environ.get("MIAB_INTEGRATION_PASSWORD"),
    reason="set MIAB_INTEGRATION_PASSWORD and MIAB_INTEGRATION_ADDRESS to run live",
)
@pytest.mark.asyncio
async def test_live_send_and_read_round_trip():  # pragma: no cover
    address = os.environ["MIAB_INTEGRATION_ADDRESS"]
    password = os.environ["MIAB_INTEGRATION_PASSWORD"]
    server = os.environ.get("MIAB_INTEGRATION_SERVER", "mx.xs.atxcf.sx")
    async with MailboxClient(address, password, server) as c:
        folders = await c.list_folders()
        assert any(f.name == "INBOX" for f in folders)
        await c.send(
            OutgoingMessage(
                to=[address],
                subject="self-test",
                body_text="hello self",
            )
        )
        # eventually the message lands; not asserted strictly here.
