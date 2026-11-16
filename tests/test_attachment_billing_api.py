"""HTTP-level tests for the attachment-storage user / admin endpoints
added on the MIAB billing branch.

Covers:
  * GET /billing/attachments/usage — own usage + projected charge.
  * POST /billing/attachments/upgrade — switch tier; auto-create
    contract if user doesn't have one yet.
  * GET /admin/billing/attachments/usage — top users by usage,
    filtered by ``user_id``.
"""

from __future__ import annotations

import unittest
import uuid
from decimal import Decimal

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core.billing import upsert_sku
from txwtf.core.db import get_session
from txwtf.core.errors import GroupError
from txwtf.core.model import (
    SKUKind,
    StorageBackendType,
    UserFile,
)

_GB = 1024 * 1024 * 1024


async def _make_admin(session, user_id):
    g = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, g.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass
    return g


def _user_file(user_id: int, *, size: int) -> UserFile:
    return UserFile(
        user_id=user_id,
        original_name=f"f-{uuid.uuid4().hex[:8]}.bin",
        mime_type="application/octet-stream",
        file_size=size,
        storage_backend=StorageBackendType.FILESYSTEM,
        storage_key=f"u{user_id}/{uuid.uuid4().hex}",
        checksum_sha256="0" * 64,
    )


class TestAttachmentEndpoints(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac, *, admin: bool = False):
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
            if admin:
                await _make_admin(session, user.id)
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_user_attachments_usage_reports_zero_for_fresh_account(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                resp = await ac.get(
                    "/billing/attachments/usage",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["used_bytes"], 0)
                self.assertEqual(Decimal(body["projected_daily_scrip"]), Decimal("0"))
                # Auto-enrolled at signup, so contract_id is not null.
                self.assertIsNotNone(body["contract_id"])
                self.assertEqual(body["sku_code"], "attachment-storage-free")
                self.assertEqual(Decimal(body["included_gb"]), Decimal("1"))

    async def test_user_attachments_usage_reports_overage(self):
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
                # 1.5 GB → 0.5 GB over → ceil → 1 GB → 1 * 0.5 = 0.5 SCRIP.
                async with get_session(self._app._engine) as session:
                    session.add(_user_file(user.id, size=int(1.5 * _GB)))
                    await session.commit()
                resp = await ac.get(
                    "/billing/attachments/usage",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["used_bytes"], int(1.5 * _GB))
                self.assertEqual(Decimal(body["projected_daily_scrip"]), Decimal("0.5"))

    async def test_user_attachments_usage_handles_files_above_int32_ceiling(self):
        """Regression: ``UserFile.file_size`` was previously a 32-bit
        INTEGER, so any single file >2 GB caused a Postgres
        ``int32 out of range`` error on insert. Verify the BIGINT
        promotion works end-to-end."""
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
                # 5 GB single file — used to overflow int32.
                size = 5 * _GB
                async with get_session(self._app._engine) as session:
                    session.add(_user_file(user.id, size=size))
                    await session.commit()
                resp = await ac.get(
                    "/billing/attachments/usage",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["used_bytes"], size)
                # 5 GB usage − 1 GB included = 4 GB overage * 0.5 = 2 SCRIP.
                self.assertEqual(Decimal(body["projected_daily_scrip"]), Decimal("2"))

    async def test_attachments_upgrade_switches_tier(self):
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
                # Admin (separate user) seeds a paid tier SKU. Admin
                # SKU CRUD requires BillingAdmin, so easier to upsert
                # directly via the DB session.
                async with get_session(self._app._engine) as session:
                    await upsert_sku(
                        session,
                        code="attachment-storage-100gb",
                        kind=SKUKind.QUOTA_USER_ATTACHMENT,
                        name="Attachment Storage 100 GB",
                        daily_scrip_cost=Decimal("2"),
                        config={
                            "default_included_gb": "100",
                            "default_overage_per_gb": "0.1",
                        },
                    )
                    await session.commit()

                resp = await ac.post(
                    "/billing/attachments/upgrade",
                    json={"sku_code": "attachment-storage-100gb"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["sku_code"], "attachment-storage-100gb")
                self.assertEqual(Decimal(body["daily_scrip_cost"]), Decimal("2"))

                # Usage endpoint now reflects the new tier.
                resp = await ac.get(
                    "/billing/attachments/usage",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(Decimal(body["included_gb"]), Decimal("100"))
                self.assertEqual(Decimal(body["overage_per_gb_scrip"]), Decimal("0.1"))
                self.assertEqual(Decimal(body["base_daily_scrip"]), Decimal("2"))
                # No files, but base cost still applies.
                self.assertEqual(Decimal(body["projected_daily_scrip"]), Decimal("2"))

    async def test_attachments_upgrade_rejects_wrong_kind(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    await upsert_sku(
                        session,
                        code="mailbox-basic",
                        kind=SKUKind.QUOTA_MAILBOX,
                        name="Mailbox",
                        daily_scrip_cost=Decimal("1"),
                    )
                    await session.commit()
                resp = await ac.post(
                    "/billing/attachments/upgrade",
                    json={"sku_code": "mailbox-basic"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("kind mismatch", resp.text.lower())

    async def test_admin_attachments_usage_lists_top_users(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _admin, admin_token = await self._register_and_login(ac, admin=True)
                user1, _ = await self._register_and_login(ac)
                user2, _ = await self._register_and_login(ac)

                async with get_session(self._app._engine) as session:
                    session.add(_user_file(user1.id, size=int(0.5 * _GB)))
                    session.add(_user_file(user2.id, size=int(1.5 * _GB)))
                    await session.commit()

                resp = await ac.get(
                    "/admin/billing/attachments/usage",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                # user2 has more storage, so should be at the top.
                self.assertGreater(body["total_users"], 0)
                top_user_ids = [r["user_id"] for r in body["rows"]]
                self.assertIn(user1.id, top_user_ids)
                self.assertIn(user2.id, top_user_ids)
                self.assertEqual(top_user_ids[0], user2.id)
                self.assertGreaterEqual(body["total_bytes"], int(2.0 * _GB))
                # Verify per-user sizes match what we wrote (admin row
                # may include other users' incidental files like
                # auto-generated avatars; total_bytes is therefore a
                # lower bound, not an exact match).
                by_uid = {r["user_id"]: r for r in body["rows"]}
                self.assertEqual(by_uid[user2.id]["used_bytes"], int(1.5 * _GB))
                self.assertEqual(by_uid[user1.id]["used_bytes"], int(0.5 * _GB))

    async def test_admin_attachments_usage_filters_by_user_id(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _admin, admin_token = await self._register_and_login(ac, admin=True)
                user1, _ = await self._register_and_login(ac)
                user2, _ = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    session.add(_user_file(user1.id, size=1_000_000))
                    session.add(_user_file(user2.id, size=2_000_000))
                    await session.commit()

                resp = await ac.get(
                    f"/admin/billing/attachments/usage?user_id={user1.id}",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["total_users"], 1)
                self.assertEqual(body["rows"][0]["user_id"], user1.id)
                self.assertEqual(body["rows"][0]["used_bytes"], 1_000_000)

    async def test_admin_attachments_usage_requires_admin(self):
        async with LifespanManager(
            self._app,
            startup_timeout=60,
            shutdown_timeout=60,
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                # Burn user id 1 first: register_user makes the genuine first
                # user the instance super-admin, and this suite does not reset
                # the database, so the user below is ordinary only if an
                # earlier test on this worker already took id 1. Without this
                # line, a worker that runs this test first gets 200 (run
                # 42347538785, gw1). Same pattern as
                # tests/test_billing_api.py::test_non_admin_cannot_modify_skus.
                await self._register_and_login(ac)
                _user, token = await self._register_and_login(ac)
                resp = await ac.get(
                    "/admin/billing/attachments/usage",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertIn(resp.status_code, (401, 403))
