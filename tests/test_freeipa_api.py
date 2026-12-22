"""
The FreeIPA, machine and SSH key routes (txwtf/api/freeipa.py) on the real
app, with tests.freeipa_fake.FakeFreeIPA behind txwtf.core.freeipa_sync.

Three app start-ups (each is slow): the admin routes, the machine routes, and
the SSH key routes, each walking its whole flow, permission refusals included.
"""

import unittest

from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlmodel import select

from tests.freeipa_fake import FakeFreeIPA
from tests.test_guests import GuestAppCase, _bearer, get_client
from txwtf.core import freeipa_sync
from txwtf.core.codes import PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import Group, GroupPermission

SETTINGS = {
    "enabled": True,
    "server": "ipa.example.test",
    "password": "fake-service-password",
    "host_domain": "hosts.example.test",
}


def _key(comment="me@laptop"):
    key = ed25519.Ed25519PrivateKey.generate().public_key()
    return (
        key.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
        + " "
        + comment
    )


class FreeIPAAppCase(GuestAppCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fake = FakeFreeIPA()
        freeipa_sync.set_transport(self.fake.transport())

    async def asyncTearDown(self):
        freeipa_sync.set_transport(None)
        await super().asyncTearDown()

    async def _grant_user_group(self, code):
        """Give the default ``user`` group a code."""
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            group = (await s.exec(select(Group).where(Group.name == "user"))).first()
            s.add(GroupPermission(group_id=group.id, permission_code=code.value))
            await s.commit()


class TestAdminRoutes(FreeIPAAppCase):
    async def test_settings_status_sync_groups_and_accounts(self):
        async with LifespanManager(self._app, startup_timeout=60) as m:
            async with get_client(m.app) as ac:
                _, _, _, admin = await self._register(ac, admin=True)
                user_id, _, _, user = await self._register(ac)

                for method, path in (
                    ("GET", "/admin/freeipa/settings"),
                    ("GET", "/admin/freeipa/status"),
                    ("POST", "/admin/freeipa/sync"),
                    ("GET", "/admin/freeipa/users"),
                    ("GET", "/admin/freeipa/groups"),
                ):
                    resp = await ac.request(method, path, headers=_bearer(user))
                    self.assertEqual(resp.status_code, 401, (method, path))

                # Off by default, and the machine routes say so.
                resp = await ac.get("/admin/freeipa/settings", headers=_bearer(admin))
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(resp.json()["enabled"])
                resp = await ac.post("/admin/freeipa/sync", headers=_bearer(admin))
                self.assertEqual(resp.json()["reason"], "freeipa_disabled")

                resp = await ac.put(
                    "/admin/freeipa/settings",
                    json={"server": "x"},
                    headers=_bearer(admin),
                )
                self.assertEqual(resp.status_code, 400)
                resp = await ac.put(
                    "/admin/freeipa/settings", json=SETTINGS, headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertTrue(body["enabled"] and body["password_configured"])
                self.assertNotIn("password", body)
                self.assertNotIn("fake-service-password", resp.text)

                resp = await ac.get("/admin/freeipa/status", headers=_bearer(admin))
                self.assertEqual(resp.status_code, 200, resp.text)
                status = resp.json()
                self.assertTrue(status["server"]["ok"])
                self.assertTrue(status["allow_all_enabled"])
                self.assertTrue(status["warnings"])

                # Map the default group: its members are pushed.
                async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
                    group = (
                        await s.exec(select(Group).where(Group.name == "user"))
                    ).first()
                resp = await ac.put(
                    f"/admin/freeipa/groups/{group.id}", json={}, headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["ipa_name"], "txwtf-user")
                self.assertIn("txwtf-user", self.fake.groups)
                resp = await ac.get("/admin/freeipa/groups", headers=_bearer(admin))
                self.assertEqual([g["ipa_name"] for g in resp.json()], ["txwtf-user"])
                resp = await ac.put(
                    "/admin/freeipa/groups/999999", json={}, headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 404)

                resp = await ac.get("/admin/freeipa/users", headers=_bearer(admin))
                states = {a["user_id"]: a["state"] for a in resp.json()}
                self.assertEqual(states[user_id], "active")
                resp = await ac.get(
                    "/admin/freeipa/users?state=conflict", headers=_bearer(admin)
                )
                self.assertEqual(resp.json(), [])

                resp = await ac.post("/admin/freeipa/sync", headers=_bearer(admin))
                self.assertTrue(resp.json()["ran"])
                self.assertEqual(resp.json()["users_created"], 0)

                resp = await ac.put(
                    f"/admin/freeipa/users/{user_id}/uid",
                    json={"uid": "other"},
                    headers=_bearer(admin),
                )
                self.assertEqual(resp.status_code, 409)  # already in FreeIPA
                resp = await ac.post(
                    f"/admin/freeipa/users/{user_id}/link",
                    json={"uid": "nobody-there"},
                    headers=_bearer(admin),
                )
                self.assertEqual(resp.status_code, 404)

                resp = await ac.delete(
                    f"/admin/freeipa/groups/{group.id}", headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn("txwtf-user", self.fake.groups)

                # FreeIPA refusing the account: the mapping is saved and the
                # report says the push didn't run; status names the reason.
                self.fake.password = "rotated"
                resp = await ac.put(
                    f"/admin/freeipa/groups/{group.id}", json={}, headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["sync"]["ran"])
                self.assertIn("refused", resp.json()["sync"]["reason"])
                resp = await ac.get("/admin/freeipa/status", headers=_bearer(admin))
                self.assertFalse(resp.json()["server"]["ok"])
                self.assertEqual(resp.json()["server"]["reason"], "invalid-password")
                # A call that must reach FreeIPA answers 502.
                await self._grant_user_group(PermissionCode.MachineOwn)
                resp = await ac.post(
                    "/machines", json={"name": "m1"}, headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 502)
                self.assertIn("refused", resp.json()["detail"])


class TestMachineRoutes(FreeIPAAppCase):
    async def test_register_grant_reset_and_remove(self):
        async with LifespanManager(self._app, startup_timeout=60) as m:
            async with get_client(m.app) as ac:
                _, _, _, admin = await self._register(ac, admin=True)
                owner_id, _, _, owner = await self._register(ac)
                _, other_name, _, other = await self._register(ac)

                # No MachineOwn yet.
                resp = await ac.post(
                    "/machines", json={"name": "m1"}, headers=_bearer(owner)
                )
                self.assertEqual(resp.status_code, 401)
                await self._grant_user_group(PermissionCode.MachineOwn)

                # Off: 503.
                resp = await ac.post(
                    "/machines", json={"name": "m1"}, headers=_bearer(owner)
                )
                self.assertEqual(resp.status_code, 503)
                await ac.put(
                    "/admin/freeipa/settings", json=SETTINGS, headers=_bearer(admin)
                )

                resp = await ac.post(
                    "/machines", json={"name": "bad name"}, headers=_bearer(owner)
                )
                self.assertEqual(resp.status_code, 400)
                resp = await ac.post(
                    "/machines",
                    json={"name": "Build1", "description": "ci"},
                    headers=_bearer(owner),
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                machine = body["machine"]
                self.assertEqual(machine["fqdn"], "build1.hosts.example.test")
                self.assertEqual(machine["owner_user_id"], owner_id)
                self.assertTrue(body["otp"])
                self.assertIn(body["otp"], body["install_command"])
                self.assertTrue(body["warnings"])
                mid = machine["id"]
                resp = await ac.post(
                    "/machines", json={"name": "build1"}, headers=_bearer(other)
                )
                self.assertEqual(resp.status_code, 409)

                # Owners see theirs; others see nothing of it.
                resp = await ac.get("/machines", headers=_bearer(owner))
                self.assertEqual([x["id"] for x in resp.json()], [mid])
                self.assertEqual(
                    (await ac.get("/machines", headers=_bearer(other))).json(), []
                )
                for method, path in (
                    ("GET", f"/machines/{mid}"),
                    ("GET", f"/machines/{mid}/grants"),
                    ("POST", f"/machines/{mid}/otp"),
                    ("DELETE", f"/machines/{mid}"),
                ):
                    resp = await ac.request(method, path, headers=_bearer(other))
                    self.assertEqual(resp.status_code, 404, (method, path))
                resp = await ac.get("/machines?all=true", headers=_bearer(owner))
                self.assertEqual(resp.status_code, 401)
                resp = await ac.get("/machines?all=true", headers=_bearer(admin))
                self.assertEqual([x["id"] for x in resp.json()], [mid])

                resp = await ac.post(
                    f"/machines/{mid}/grants",
                    json={"username": other_name, "sudo": True},
                    headers=_bearer(owner),
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                grant = resp.json()
                self.assertEqual(grant["name"], other_name)
                rule = f"txwtf-m{mid}"
                self.assertIn(
                    other_name.lower(), self.fake.sudorules[rule]["memberuser_user"]
                )
                for bad in (
                    {"username": "nosuch-user"},
                    {"group": "nosuch-group"},
                    {"user_id": "7"},
                    {"username": other_name, "sudo": "yes"},
                    {},
                ):
                    resp = await ac.post(
                        f"/machines/{mid}/grants", json=bad, headers=_bearer(owner)
                    )
                    self.assertIn(resp.status_code, (400, 404), bad)
                resp = await ac.post(
                    f"/machines/{mid}/grants",
                    json={"group": "user"},
                    headers=_bearer(owner),
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                resp = await ac.get(f"/machines/{mid}/grants", headers=_bearer(owner))
                self.assertEqual(len(resp.json()), 2)

                resp = await ac.delete(
                    f"/machines/{mid}/grants/{grant['id']}", headers=_bearer(owner)
                )
                self.assertEqual(resp.status_code, 200)
                resp = await ac.delete(
                    f"/machines/{mid}/grants/{grant['id']}", headers=_bearer(owner)
                )
                self.assertEqual(resp.status_code, 404)

                resp = await ac.post(f"/machines/{mid}/otp", headers=_bearer(owner))
                self.assertEqual(resp.status_code, 200)
                self.assertNotEqual(resp.json()["otp"], body["otp"])
                self.fake.enroll("build1.hosts.example.test")
                resp = await ac.post(f"/machines/{mid}/otp", headers=_bearer(owner))
                self.assertEqual(resp.status_code, 409)
                resp = await ac.post(f"/machines/{mid}/otp", headers=_bearer(admin))
                self.assertEqual(resp.status_code, 200)

                resp = await ac.get(f"/machines/{mid}", headers=_bearer(owner))
                self.assertEqual(resp.json()["fqdn"], "build1.hosts.example.test")
                resp = await ac.delete(f"/machines/{mid}", headers=_bearer(owner))
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn("build1.hosts.example.test", self.fake.hosts)
                self.assertNotIn(rule, self.fake.hbacrules)
                resp = await ac.get(f"/machines/{mid}", headers=_bearer(owner))
                self.assertEqual(resp.status_code, 404)


class TestSSHKeyRoutes(FreeIPAAppCase):
    async def test_own_and_admin_keys(self):
        async with LifespanManager(self._app, startup_timeout=60) as m:
            async with get_client(m.app) as ac:
                _, _, _, admin = await self._register(ac, admin=True)
                user_id, _, _, user = await self._register(ac)

                # Kept while the integration is off.
                key = _key()
                resp = await ac.post(
                    "/user/ssh-keys", json={"key": key}, headers=_bearer(user)
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                added = resp.json()
                self.assertEqual(added["key"], key)
                self.assertTrue(added["fingerprint"].startswith("SHA256:"))
                resp = await ac.post(
                    "/user/ssh-keys", json={"key": key}, headers=_bearer(user)
                )
                self.assertEqual(resp.status_code, 400)
                resp = await ac.post(
                    "/user/ssh-keys",
                    json={"key": "ssh-dss AAAA"},
                    headers=_bearer(user),
                )
                self.assertEqual(resp.status_code, 400)
                resp = await ac.get("/user/ssh-keys", headers=_bearer(user))
                self.assertEqual([k["id"] for k in resp.json()], [added["id"]])

                # Someone else's key is not yours to delete.
                resp = await ac.delete(
                    f"/user/ssh-keys/{added['id']}", headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 404)
                resp = await ac.get(
                    f"/admin/users/{user_id}/ssh-keys", headers=_bearer(user)
                )
                self.assertEqual(resp.status_code, 401)
                resp = await ac.get(
                    f"/admin/users/{user_id}/ssh-keys", headers=_bearer(admin)
                )
                self.assertEqual(len(resp.json()), 1)
                resp = await ac.delete(
                    f"/admin/users/{user_id}/ssh-keys/{added['id']}",
                    headers=_bearer(admin),
                )
                self.assertEqual(resp.status_code, 200)
                resp = await ac.delete(
                    f"/admin/users/{user_id}/ssh-keys/{added['id']}",
                    headers=_bearer(admin),
                )
                self.assertEqual(resp.status_code, 404)
                resp = await ac.delete(
                    f"/user/ssh-keys/{added['id']}", headers=_bearer(user)
                )
                self.assertEqual(resp.status_code, 404)
                self.assertEqual(
                    (await ac.get("/user/ssh-keys", headers=_bearer(user))).json(), []
                )


if __name__ == "__main__":
    unittest.main()
