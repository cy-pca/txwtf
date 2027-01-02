"""HTTP-level integration tests for the new mailbox attachment surfaces.

Covers two endpoints that didn't have API-level coverage when they
were introduced on the ``webmail-recipient-autocomplete`` stacked PR:

* ``POST /mail/{account_id}/send`` with ``existing_file_ids`` -- the
  body should be hydrated from the caller's ``UserFile`` set, subject
  to ownership / visibility rules.
* ``POST /mail/{account_id}/folders/{folder}/messages/{uid}/attachments/{i}/save-to-files``
  -- pulling bytes from a stubbed IMAP client into a new ``UserFile``
  row owned by the caller.

Both ``MailboxClient`` and ``MailInABoxConfig`` settings are monkey-
patched so the tests run hermetically without IMAP/SMTP/MIAB.
"""

from __future__ import annotations

import base64
import hashlib
import unittest
import uuid
from typing import List, Tuple
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import txwtf.api.mailbox as mailbox_api
from txwtf.api import create_app
from txwtf.core import (
    gen_user,
    register_user,
)
from txwtf.core.db import get_session
from txwtf.core.mailbox import OutgoingMessage
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    UserFile,
)
from txwtf.core.storage import get_storage_backend

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeMailboxClient:
    """Implements just enough of :class:`MailboxClient` for the two
    endpoints we exercise here.

    Captures the last :class:`OutgoingMessage` passed to :meth:`send`
    so callers can assert on it, and returns canned attachment tuples
    for :meth:`get_attachment_bytes`.
    """

    last_instance: "_FakeMailboxClient | None" = None

    def __init__(self, attachments: List[Tuple[str, str, bytes]] | None = None):
        self.sent: List[OutgoingMessage] = []
        self._attachments = attachments or []
        type(self).last_instance = self

    async def __aenter__(self) -> "_FakeMailboxClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def send(self, message: OutgoingMessage) -> str:
        self.sent.append(message)
        return f"<fake-{uuid.uuid4().hex}@tx.wtf>"

    async def get_attachment_bytes(
        self, folder: str, uid: int, attachment_index: int
    ) -> Tuple[str, str, bytes]:
        try:
            return self._attachments[attachment_index]
        except IndexError as exc:  # pragma: no cover - guard
            raise AssertionError(
                f"fake attachment index {attachment_index} out of range"
            ) from exc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_account(engine, user_id: int, email: str) -> int:
    async with get_session(engine) as session:
        addr = EmailAddress(
            email=email,
            domain=email.split("@", 1)[1],
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user_id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
            # _open_client is mocked out so the value here is irrelevant,
            # but EmailAddress.miab_password_enc is non-null for active
            # mailboxes in the real flow.
            miab_password_enc="v1:fake",
        )
        session.add(addr)
        await session.commit()
        await session.refresh(addr)
        return addr.id


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestSendWithExistingFileIds(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def _stage_user_file(
        self,
        user_id: int,
        *,
        name: str,
        payload: bytes,
        is_global: bool = False,
        owner_id: int | None = None,
    ) -> int:
        """Push ``payload`` into the active storage backend and create a
        matching ``UserFile`` row owned by ``owner_id`` (defaults to
        ``user_id``). Returns the new ``UserFile.id``."""
        storage = get_storage_backend()
        stored = await storage.store(
            file_data=payload,
            filename=name,
            mime_type="application/octet-stream",
            user_id=owner_id if owner_id is not None else user_id,
        )
        async with get_session(self._app._engine) as session:
            uf = UserFile(
                user_id=owner_id if owner_id is not None else user_id,
                original_name=name,
                mime_type="application/octet-stream",
                file_size=len(payload),
                storage_backend=stored.backend_type,
                storage_key=stored.storage_key,
                preview_storage_key=stored.preview_storage_key,
                checksum_sha256=hashlib.sha256(payload).hexdigest(),
                is_global=is_global,
            )
            session.add(uf)
            await session.commit()
            await session.refresh(uf)
            return uf.id

    async def test_send_hydrates_existing_file_ids_into_outgoing_attachments(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                account_id = await _make_account(
                    self._app._engine, user.id, "me@tx.wtf"
                )
                file_id_a = await self._stage_user_file(
                    user.id,
                    name="alpha.bin",
                    payload=b"AAAA",
                )
                file_id_b = await self._stage_user_file(
                    user.id,
                    name="beta.bin",
                    payload=b"BBBBB",
                )

                async def _fake_open(session, addr, host):
                    return _FakeMailboxClient()

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers={"Authorization": f"Bearer {token}"},
                        json={
                            "to": ["dest@example.com"],
                            "subject": "hi",
                            "body_text": "hello",
                            # Inline + existing combined; existing files
                            # should appear AFTER the inline ones, in
                            # request order.
                            "attachments": [
                                {
                                    "filename": "inline.txt",
                                    "content_type": "text/plain",
                                    "data_base64": base64.b64encode(b"INLINE").decode(),
                                }
                            ],
                            "existing_file_ids": [file_id_b, file_id_a],
                        },
                    )
        self.assertEqual(resp.status_code, 200, resp.text)
        sent = _FakeMailboxClient.last_instance
        assert sent is not None and sent.sent
        msg = sent.sent[-1]
        # 1 inline + 2 hydrated existing files, order preserved.
        names = [a[0] for a in msg.attachments]
        self.assertEqual(names, ["inline.txt", "beta.bin", "alpha.bin"])
        payloads = [a[2] for a in msg.attachments]
        self.assertEqual(payloads[0], b"INLINE")
        self.assertEqual(payloads[1], b"BBBBB")
        self.assertEqual(payloads[2], b"AAAA")

    async def test_send_rejects_unknown_file_id(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                account_id = await _make_account(
                    self._app._engine, user.id, "me2@tx.wtf"
                )

                async def _fake_open(session, addr, host):
                    return _FakeMailboxClient()

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers={"Authorization": f"Bearer {token}"},
                        json={
                            "to": ["dest@example.com"],
                            "subject": "hi",
                            "body_text": "hello",
                            "attachments": [],
                            "existing_file_ids": [999_999],
                        },
                    )
        self.assertEqual(resp.status_code, 404, resp.text)

    async def test_send_rejects_other_users_file(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user_a, token_a = await self._register_and_login(ac)
                user_b, _token_b = await self._register_and_login(ac)
                account_id = await _make_account(
                    self._app._engine, user_a.id, "a@tx.wtf"
                )
                # File owned by user_b, NOT shared.
                other_file_id = await self._stage_user_file(
                    user_b.id,
                    name="secret.bin",
                    payload=b"SECRET",
                    owner_id=user_b.id,
                )

                async def _fake_open(session, addr, host):
                    return _FakeMailboxClient()

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers={"Authorization": f"Bearer {token_a}"},
                        json={
                            "to": ["dest@example.com"],
                            "subject": "hi",
                            "body_text": "hello",
                            "attachments": [],
                            "existing_file_ids": [other_file_id],
                        },
                    )
        # Caller cannot see the file at all -> 404 (visibility filter
        # excludes it before the ownership check fires).
        self.assertIn(resp.status_code, (403, 404), resp.text)

    async def test_send_allows_global_file_from_any_caller(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user_a, token_a = await self._register_and_login(ac)
                user_b, _token_b = await self._register_and_login(ac)
                account_id = await _make_account(
                    self._app._engine, user_a.id, "a2@tx.wtf"
                )
                # Owned by user_b but marked global.
                global_file_id = await self._stage_user_file(
                    user_b.id,
                    name="public.bin",
                    payload=b"PUBLIC",
                    owner_id=user_b.id,
                    is_global=True,
                )

                async def _fake_open(session, addr, host):
                    return _FakeMailboxClient()

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/send",
                        headers={"Authorization": f"Bearer {token_a}"},
                        json={
                            "to": ["dest@example.com"],
                            "subject": "hi",
                            "body_text": "hello",
                            "attachments": [],
                            "existing_file_ids": [global_file_id],
                        },
                    )
        self.assertEqual(resp.status_code, 200, resp.text)
        msg = _FakeMailboxClient.last_instance.sent[-1]
        self.assertEqual([a[0] for a in msg.attachments], ["public.bin"])
        self.assertEqual(msg.attachments[0][2], b"PUBLIC")


class TestSaveAttachmentToFiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_save_attachment_creates_userfile_owned_by_caller(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                account_id = await _make_account(
                    self._app._engine, user.id, "save@tx.wtf"
                )

                payload = b"PDF-CONTENTS"
                client = _FakeMailboxClient(
                    attachments=[("report.pdf", "application/pdf", payload)]
                )

                async def _fake_open(session, addr, host):
                    return client

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/folders/INBOX/messages/123/attachments/0/save-to-files",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"description": "from-mail-test"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["original_name"], "report.pdf")
                self.assertEqual(body["mime_type"], "application/pdf")
                self.assertEqual(body["file_size"], len(payload))
                new_file_id = body["id"]

                # Verify the UserFile row exists, is owned by caller,
                # and that bytes round-trip through the storage
                # backend. Done inside the LifespanManager so the
                # in-memory engine's connection pool is still alive.
                async with get_session(self._app._engine) as session:
                    row = (
                        (
                            await session.execute(
                                select(UserFile).where(UserFile.id == new_file_id)
                            )
                        )
                        .scalars()
                        .first()
                    )
                assert row is not None
                self.assertEqual(row.user_id, user.id)
                self.assertEqual(row.file_size, len(payload))
                self.assertEqual(row.description, "from-mail-test")
                # Whichever backend is configured: filesystem in the unit
                # lane, S3 in the SeaweedFS lane.
                storage = get_storage_backend()
                self.assertEqual(row.storage_backend, storage.backend_type)
                roundtripped = await storage.retrieve(row.storage_key)
                self.assertEqual(roundtripped, payload)

    async def test_save_attachment_default_description_includes_uid_and_folder(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                account_id = await _make_account(
                    self._app._engine, user.id, "save2@tx.wtf"
                )

                client = _FakeMailboxClient(
                    attachments=[("logo.png", "image/png", b"\x89PNG...")]
                )

                async def _fake_open(session, addr, host):
                    return client

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/folders/INBOX/messages/42/attachments/0/save-to-files",
                        headers={"Authorization": f"Bearer {token}"},
                        json={},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                new_file_id = resp.json()["id"]
                async with get_session(self._app._engine) as session:
                    row = (
                        (
                            await session.execute(
                                select(UserFile).where(UserFile.id == new_file_id)
                            )
                        )
                        .scalars()
                        .first()
                    )
                assert row is not None
                # The endpoint stamps a sensible default description
                # so users can tell where an auto-saved file came
                # from.
                self.assertIn("uid=42", row.description or "")
                self.assertIn("INBOX", row.description or "")

    async def test_save_attachment_rejects_other_users_account(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user_a, _token_a = await self._register_and_login(ac)
                user_b, token_b = await self._register_and_login(ac)
                # Mailbox owned by user_a; user_b cannot save its
                # attachments anywhere.
                account_id = await _make_account(
                    self._app._engine, user_a.id, "owned-by-a@tx.wtf"
                )

                client = _FakeMailboxClient(
                    attachments=[("x.bin", "application/octet-stream", b"X")]
                )

                async def _fake_open(session, addr, host):
                    return client

                with patch.object(mailbox_api, "_open_client", _fake_open):
                    resp = await ac.post(
                        f"/mail/{account_id}/folders/INBOX/messages/1/attachments/0/save-to-files",
                        headers={"Authorization": f"Bearer {token_b}"},
                        json={},
                    )
        self.assertEqual(resp.status_code, 403, resp.text)
