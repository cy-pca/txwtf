"""HTTP-level tests for mailbox export and restore.

Export streams a tar archive of mbox files (one per IMAP folder) for a
mailbox the caller owns; restore uploads such an archive and APPENDs
each contained message into the matching folder via IMAP.
"""

import io
import tarfile
import unittest
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from tests.test_mailbox_delete_api import _make_mailbox_for


class _Folder:
    def __init__(self, name, flags=("\\HasNoChildren",)):
        self.name = name
        self.flags = list(flags)


class FakeMailboxClient:
    """In-memory fake of MailboxClient suitable for export+restore."""

    def __init__(self, folders=None):
        # folders: dict[str, list[bytes]]  raw RFC822 per uid (1-indexed)
        self._messages = folders or {
            "INBOX": [
                b"From: a@b.test\r\nSubject: hi 1\r\n\r\nbody one\r\n",
                b"From: a@b.test\r\nSubject: hi 2\r\n\r\nbody two\r\n",
            ],
            "Drafts": [
                b"From: c@d.test\r\nSubject: draft\r\n\r\ndraft body\r\n",
            ],
        }
        self.appended = []  # list[(folder, raw)]

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def list_folders(self):
        return [_Folder(name) for name in self._messages.keys()]

    async def iter_folder_uids(self, folder):
        msgs = self._messages.get(folder, [])
        return list(range(1, len(msgs) + 1))

    async def fetch_message_raw(self, folder, uid):
        msgs = self._messages.get(folder, [])
        if 1 <= uid <= len(msgs):
            return msgs[uid - 1], ["\\Seen"]
        return b"", []

    async def ensure_folder(self, folder):
        self._messages.setdefault(folder, [])

    async def append_message(self, folder, raw, flags=None):
        self._messages.setdefault(folder, []).append(raw)
        self.appended.append((folder, raw))


async def _fake_get_cfg(session):
    class _Cfg:
        configured = True
        api_base_url = "https://mx.test.invalid/admin"

    return _Cfg()


class TestMailboxExportRestore(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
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

    async def test_export_streams_tar_with_mbox_per_folder(self):
        from txwtf.api import mailbox as mailbox_api

        fake = FakeMailboxClient()

        async def _fake_open_client(session, addr, hostname):
            return fake

        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, user.id)

                with (
                    patch.object(mailbox_api, "_open_client", _fake_open_client),
                    patch.object(
                        mailbox_api,
                        "get_miab_config_from_settings",
                        _fake_get_cfg,
                    ),
                ):
                    resp = await ac.get(
                        f"/mail/accounts/{addr.id}/export",
                        headers={"Authorization": f"Bearer {token}"},
                    )

                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.headers["content-type"], "application/x-tar")
                self.assertEqual(resp.headers["x-mailbox-total-messages"], "3")
                self.assertEqual(resp.headers["x-mailbox-folder-count"], "2")

                # The export should also have been copied into the
                # user's file attachment space; the response advertises
                # the resulting UserFile id via a header.
                user_file_id_hdr = resp.headers.get("x-mailbox-user-file-id")
                self.assertIsNotNone(
                    user_file_id_hdr,
                    "export endpoint did not save UserFile",
                )
                from txwtf.core.model import UserFile

                async with get_session(self._app._engine) as session:
                    uf = await session.get(UserFile, int(user_file_id_hdr))
                    self.assertIsNotNone(uf)
                    self.assertEqual(uf.user_id, user.id)
                    self.assertEqual(uf.mime_type, "application/x-tar")
                    self.assertEqual(uf.file_size, len(resp.content))
                    self.assertTrue(uf.is_private)
                    self.assertIn(addr.email, uf.description or "")

                tar = tarfile.open(fileobj=io.BytesIO(resp.content), mode="r")
                names = sorted(m.name for m in tar.getmembers())
                self.assertEqual(names, ["Drafts.mbox", "INBOX.mbox"])
                inbox_data = tar.extractfile("INBOX.mbox").read()
                # Two messages separated by From_ markers
                self.assertEqual(inbox_data.count(b"From - "), 2)
                self.assertIn(b"Subject: hi 1", inbox_data)
                self.assertIn(b"Subject: hi 2", inbox_data)

    async def test_restore_uploads_tar_and_appends(self):
        from txwtf.api import mailbox as mailbox_api

        # Build a tar with two folders.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            inbox = (
                b"From - Mon Jan 01 00:00:00 2026\n"
                b"From: x@y.test\nSubject: msg1\n\nbody1\n\n"
                b"From - Mon Jan 01 00:00:00 2026\n"
                b"From: x@y.test\nSubject: msg2\n\nbody2\n\n"
            )
            ti = tarfile.TarInfo(name="INBOX.mbox")
            ti.size = len(inbox)
            tar.addfile(ti, io.BytesIO(inbox))
            sent = (
                b"From - Mon Jan 01 00:00:00 2026\n"
                b"From: x@y.test\nSubject: sent1\n\nsent body\n\n"
            )
            ti2 = tarfile.TarInfo(name="Sent.mbox")
            ti2.size = len(sent)
            tar.addfile(ti2, io.BytesIO(sent))
        archive_bytes = buf.getvalue()

        fake = FakeMailboxClient(folders={})

        async def _fake_open_client(session, addr, hostname):
            return fake

        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, user.id)

                with (
                    patch.object(mailbox_api, "_open_client", _fake_open_client),
                    patch.object(
                        mailbox_api,
                        "get_miab_config_from_settings",
                        _fake_get_cfg,
                    ),
                ):
                    resp = await ac.post(
                        f"/mail/accounts/{addr.id}/restore",
                        headers={"Authorization": f"Bearer {token}"},
                        files={
                            "archive": (
                                "backup.tar",
                                archive_bytes,
                                "application/x-tar",
                            )
                        },
                    )

                self.assertEqual(resp.status_code, 200, resp.text)
                payload = resp.json()
                self.assertEqual(payload["appended"], 3)
                self.assertEqual(payload["folders"], 2)
                self.assertEqual(payload["failed"], 0)
                self.assertEqual(payload["per_folder"]["INBOX"], 2)
                self.assertEqual(payload["per_folder"]["Sent"], 1)
                self.assertEqual(len(fake.appended), 3)

    async def test_export_other_users_mailbox_403(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                victim, _ = await self._register_and_login(ac)
                _attacker, attacker_tok = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, victim.id)
                resp = await ac.get(
                    f"/mail/accounts/{addr.id}/export",
                    headers={"Authorization": f"Bearer {attacker_tok}"},
                )
                self.assertEqual(resp.status_code, 403, resp.text)

    async def test_restore_rejects_empty_archive(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, user.id)
                resp = await ac.post(
                    f"/mail/accounts/{addr.id}/restore",
                    headers={"Authorization": f"Bearer {token}"},
                    files={
                        "archive": (
                            "empty.tar",
                            b"",
                            "application/x-tar",
                        )
                    },
                )
                self.assertEqual(resp.status_code, 400, resp.text)


if __name__ == "__main__":
    unittest.main()
