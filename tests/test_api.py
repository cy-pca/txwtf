"""
Tests for the txwtf.api module.
"""

import os
import tempfile
from contextlib import asynccontextmanager
from decimal import Decimal
import unittest
import uuid
from uuid import uuid4
import random

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from faker import Faker

from txwtf.api import create_app
from txwtf.api.model import User, GroupAssociationReq, UserProfileResponse
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core.db import get_session
from txwtf.core import (
    authorized_session_verify,
    decode_jwt,
    register_user,
    hash,
    gen_user,
    get_user,
    create_group,
    add_user_to_group,
    add_group_permission,
    get_or_create_admin_group,
)
from txwtf.version import version


from txwtf.core.errors import GroupError


async def make_user_admin(session, user_id):
    """Helper function to make a user an admin by adding them to the admin group.

    If the user is already in the admin group, this is a no-op.
    """
    admin_group = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        # User is already in the admin group
        pass


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        # Ensure the database engine is properly disposed to avoid hanging connections
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_root(self):
        """ "
        Test the default endpoint
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    "txwtf v{}".format(version) in response.json()["message"]
                )

    async def test_frontend_assets_send_no_cache_headers(self):
        """Regression for #292 / PR #90.

        Frontend assets (static JS/CSS, the SPA shell, and the bare /app
        route) must include a revalidating Cache-Control header so users
        don't get stuck on a stale app.js after a deploy.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                for path in (
                    "/",
                    "/app",
                    "/static/js/app.js",
                    "/static/css/app.css",
                ):
                    response = await ac.get(path)
                    cc = response.headers.get("cache-control", "")
                    self.assertIn(
                        "no-cache",
                        cc.lower(),
                        f"{path} missing no-cache: {cc!r}",
                    )
                    self.assertIn(
                        "must-revalidate",
                        cc.lower(),
                        f"{path} missing must-revalidate: {cc!r}",
                    )

    async def test_api_endpoints_do_not_send_no_cache_headers(self):
        """The no-cache middleware must only apply to frontend asset paths.

        JSON API responses (e.g. /health) should not be tagged with the
        revalidation header — that's harmless but signals the middleware
        is overreaching.
        """
        # 90s startup: this test flaked on a heavily loaded self-hosted
        # runner where a fresh FastAPI app couldn't start inside 30s.
        async with LifespanManager(
            self._app, startup_timeout=90, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/health")
                cc = response.headers.get("cache-control", "")
                self.assertNotIn("must-revalidate", cc.lower())

    async def test_register(self):
        """ "
        Test the user registration endpoint.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                    "verify_password": password,
                    "name": name,
                    "email": email,
                }
                response = await ac.post("/user/register", json=data)

        # then
        self.assertEqual(response.status_code, 200)

        retval = response.json()
        self.assertEqual(retval["username"], data["username"])
        self.assertEqual(retval["name"], data["name"])
        self.assertEqual(retval["email"], data["email"])

    async def test_register_adds_user_to_default_group(self):
        """
        Test that registering a new user via the API adds them to the
        default user group with appropriate permissions.

        This is a CRITICAL security test - without default group membership,
        users cannot perform any actions after registration.
        """
        # with
        fakeuser = gen_user()
        data = {
            "username": fakeuser.username,
            "password": fakeuser.password,
            "verify_password": fakeuser.password,
            "name": fakeuser.name,
            "email": fakeuser.email,
        }

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register the user via the API endpoint
                response = await ac.post("/user/register", json=data)
                self.assertEqual(
                    response.status_code, 200, f"Registration failed: {response.json()}"
                )
                user_data = response.json()
                user_id = user_data["id"]

                # Login to get a token
                login_response = await ac.post(
                    "/user/login",
                    json={"username": fakeuser.username, "password": fakeuser.password},
                )
                self.assertEqual(login_response.status_code, 200)
                token = login_response.json()["token"]

                # Use the token to query the user's groups
                headers = {"Authorization": f"Bearer {token}"}
                groups_response = await ac.get(
                    f"/user/groups?user_id={user_id}", headers=headers
                )

        # then
        self.assertEqual(groups_response.status_code, 200)
        groups = groups_response.json()

        # User should be in at least one group (the default user group)
        self.assertGreaterEqual(
            len(groups),
            1,
            "Newly registered user should be added to at least one group (default user group)",
        )

        # Verify the user is in the default "user" group
        group_names = [g["name"] for g in groups]
        self.assertIn(
            "user", group_names, "Newly registered user should be in the 'user' group"
        )

    async def test_register_user_has_default_permissions(self):
        """
        Test that a user registered via the API has the expected default
        permissions from the default user group.

        This is a CRITICAL security test - users need specific permissions
        to use the application after registration.
        """
        # with
        fakeuser = gen_user()
        data = {
            "username": fakeuser.username,
            "password": fakeuser.password,
            "verify_password": fakeuser.password,
            "name": fakeuser.name,
            "email": fakeuser.email,
        }

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register the user via the API endpoint
                response = await ac.post("/user/register", json=data)
                self.assertEqual(response.status_code, 200)
                user_data = response.json()
                user_id = user_data["id"]

                # Login to get a token
                login_response = await ac.post(
                    "/user/login",
                    json={"username": fakeuser.username, "password": fakeuser.password},
                )
                self.assertEqual(login_response.status_code, 200)
                token = login_response.json()["token"]

                # Use the token to query the user's profile (self-read via /user/)
                headers = {"Authorization": f"Bearer {token}"}
                profile_response = await ac.get("/user/", headers=headers)

        # then - user should be able to read their own profile
        self.assertEqual(
            profile_response.status_code,
            200,
            "User should be able to read their own profile (requires UserReadAsSelf permission)",
        )
        profile = profile_response.json()
        self.assertEqual(profile["username"], fakeuser.username)

    async def test_register_user_can_read_own_groups(self):
        """
        Test that a user registered via the API can read their own groups.

        This requires UserReadGroupsSelf permission from the default user group.
        """
        # with
        fakeuser = gen_user()
        data = {
            "username": fakeuser.username,
            "password": fakeuser.password,
            "verify_password": fakeuser.password,
            "name": fakeuser.name,
            "email": fakeuser.email,
        }

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register the user via the API endpoint
                response = await ac.post("/user/register", json=data)
                self.assertEqual(response.status_code, 200)
                user_data = response.json()
                user_id = user_data["id"]

                # Login to get a token
                login_response = await ac.post(
                    "/user/login",
                    json={"username": fakeuser.username, "password": fakeuser.password},
                )
                self.assertEqual(login_response.status_code, 200)
                token = login_response.json()["token"]

                # Use the token to query the user's own group memberships
                headers = {"Authorization": f"Bearer {token}"}
                memberships_response = await ac.get(
                    f"/user/memberships?user_id={user_id}", headers=headers
                )

        # then - user should be able to read their own groups
        self.assertEqual(
            memberships_response.status_code,
            200,
            "User should be able to read their own groups (requires UserReadGroupsSelf permission)",
        )
        memberships = memberships_response.json()
        self.assertGreaterEqual(
            len(memberships), 1, "User should have at least one group membership"
        )

    async def test_register_user_can_edit_own_profile(self):
        """
        Test that a user registered via the API can edit their own profile.

        This requires UserWriteSelf permission from the default user group.
        """
        # with
        fakeuser = gen_user()
        data = {
            "username": fakeuser.username,
            "password": fakeuser.password,
            "verify_password": fakeuser.password,
            "name": fakeuser.name,
            "email": fakeuser.email,
        }

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register the user via the API endpoint
                response = await ac.post("/user/register", json=data)
                self.assertEqual(response.status_code, 200)
                user_data = response.json()
                user_id = user_data["id"]

                # Login to get a token
                login_response = await ac.post(
                    "/user/login",
                    json={"username": fakeuser.username, "password": fakeuser.password},
                )
                self.assertEqual(login_response.status_code, 200)
                token = login_response.json()["token"]

                # Update own profile
                headers = {"Authorization": f"Bearer {token}"}
                new_name = "Updated Name"
                update_response = await ac.put(
                    "/user/update",
                    json={"user_id": user_id, "name": new_name},
                    headers=headers,
                )

        # then - user should be able to edit their own profile
        self.assertEqual(
            update_response.status_code,
            200,
            "User should be able to edit their own profile (requires UserWriteSelf permission)",
        )
        updated_profile = update_response.json()
        self.assertEqual(updated_profile["name"], new_name)

    async def test_login(self):
        """
        Test a login.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)

        # then
        self.assertEqual(response.status_code, 200)

        retval = response.json()
        self.assertTrue("token" in retval)

    async def test_login_password_fail(self):
        """
        Test a login failure because of invalid password.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": "bollocks",
                }
                response = await ac.post("/user/login", json=data)

        # then
        self.assertEqual(response.status_code, 400)

    async def test_login_username_fail(self):
        """
        Test a login failure because of invalid username.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": "bollocks",
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)

        # then
        self.assertEqual(response.status_code, 400)

    async def test_query_with_bad_token(self):
        """
        Test session data after login with a bad token triggering an error.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"] + "garbage"
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.get("/user/sessions")

        # then
        self.assertEqual(response.status_code, 401)

    async def test_sessions(self):
        """
        Test session data after login.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"]
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.get("/user/sessions")

            # then
            self.assertEqual(response.status_code, 200)

            retval = response.json()
            self.assertEqual(hash(self._app._jwt_secret), retval[0]["hashed_secret"])
            async with get_session(self._app._engine) as session:
                authorized_session_fail = False
                try:
                    payload = decode_jwt(
                        self._app._jwt_secret, self._app._jwt_algorithm, token
                    )
                    await authorized_session_verify(
                        session, payload["uuid"], self._app._jwt_secret
                    )
                except:
                    authorized_session_fail = True

            self.assertFalse(authorized_session_fail)

    async def test_multiple_sessions(self):
        """
        Test session data after login multiple times.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        tokens = []
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                # log in twice
                data = {
                    "username": username,
                    "password": password,
                }

                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"]
                tokens.append(token)

                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"]
                tokens.append(token)

            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.get("/user/sessions")

            # then
            self.assertEqual(response.status_code, 200)

            retval = response.json()
            self.assertEqual(len(retval), 2)

            for i, ret in enumerate(retval):
                self.assertEqual(hash(self._app._jwt_secret), ret["hashed_secret"])
                async with get_session(self._app._engine) as session:
                    authorized_session_fail = False
                    try:
                        payload = decode_jwt(
                            self._app._jwt_secret, self._app._jwt_algorithm, tokens[i]
                        )
                        await authorized_session_verify(
                            session, payload["uuid"], self._app._jwt_secret
                        )
                    except:
                        authorized_session_fail = True

                self.assertFalse(authorized_session_fail)

    async def test_logout(self):
        """
        Test log out functionality.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"]

            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.get("/user/sessions")

            # then
            self.assertEqual(response.status_code, 200)
            retval = response.json()
            self.assertEqual(len(retval), 1)

            # when
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.post("/user/logout")

            # then
            self.assertEqual(response.status_code, 200)

            # when
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.get("/user/sessions")

            # then
            self.assertEqual(response.status_code, 401)

    async def test_logout_failure_without_auth(self):
        """ "
        Test the default endpoint
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/logout")
                self.assertEqual(response.status_code, 401)

    async def test_user_get_self(self):
        """
        Test get self user record
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # with
            fakeuser = gen_user()
            async with get_session(self._app._engine) as session:
                await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                    add_user_to_default_group=True,
                )
            async with get_client(manager.app) as ac:
                data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=data)
                retval = response.json()
                user_id = User(**retval["user"]).id
                token = retval["token"]

            # when
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                # note, getting /user throws a 307
                # TODO: add a test for this redirect
                response = await ac.get("/user/")

            # then
            self.assertEqual(response.status_code, 200)

            # Response is now UserProfileResponse which includes emblems and groups
            profile = response.json()
            self.assertEqual(profile["id"], user_id)
            self.assertEqual(profile["username"], fakeuser.username)
            # UserProfileResponse doesn't include password field
            self.assertNotIn("password", profile)
            # Verify new fields exist
            self.assertIn("emblems", profile)
            self.assertIn("groups", profile)
            self.assertIsInstance(profile["emblems"], list)
            self.assertIsInstance(profile["groups"], list)

    async def test_user_get_all(self):
        """
        Test get all users
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Count existing users first (there may be system users like escrow)
            admin_fake = gen_user()
            async with get_session(self._app._engine) as session:
                admin = await register_user(
                    session,
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                )
                await make_user_admin(session, admin.id)

            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                token = response.json()["token"]

            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/user/all")
                initial_count = len(response.json())

            # Now add more users
            num_new_users = 9
            fakeusers = [admin_fake]
            async with get_session(self._app._engine) as session:
                for _ in range(num_new_users):
                    fakeuser = gen_user()
                    fakeusers.append(fakeuser)
                    await register_user(
                        session,
                        fakeuser.username,
                        fakeuser.password,
                        fakeuser.password,
                        fakeuser.name,
                        fakeuser.email,
                    )

            # when
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/user/all")

            # then
            retval = response.json()
            self.assertEqual(response.status_code, 200)
            # We added num_new_users more users to the initial count
            self.assertEqual(len(retval), initial_count + num_new_users)
            self.assertEqual(retval[0]["password"], "")

    async def test_permissions_system(self):
        """
        Test the permissions system by creating an admin, setting up a group with all permissions,
        adding users to it, verifying group membership, and verifying access changes.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user
            admin_fake = gen_user()
            admin_data = {
                "username": admin_fake.username,
                "password": admin_fake.password,
                "verify_password": admin_fake.password,
                "name": admin_fake.name,
                "email": admin_fake.email,
                "add_user_to_default_group": False,
            }
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/register", json=admin_data)
            self.assertEqual(response.status_code, 200)
            admin_user = response.json()
            admin_id = admin_user["id"]
            self.assertIsInstance(admin_id, int)  # Just verify it's an integer ID

            # Make the user an admin
            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Login as admin
            async with get_client(manager.app) as ac:
                login_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                }
                response = await ac.post("/user/login", json=login_data)
            self.assertEqual(response.status_code, 200)
            admin_token = response.json()["token"]

            # Create admin group with unique name
            unique_group_name = f"admins_{uuid4().hex[:8]}"
            group_data = {
                "group_name": unique_group_name,
                "description": "Group with all permissions",
                "permissions": [],
                "add_creator_to_group": True,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post("/group/", json=group_data)
            self.assertEqual(response.status_code, 200)
            group = response.json()
            group_id = group["id"]

            # Add all permissions to group (1 to PermissionCode.NUM_CODES-1)
            perm_data = {
                "group_id": group_id,
                "permission_codes": list(range(1, PermissionCode.NUM_CODES)),
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post("/perms/", json=perm_data)
            self.assertEqual(response.status_code, 200)

            # Register test users
            num_users = 3
            users = []
            user_tokens = []
            for i in range(num_users):
                user_fake = gen_user()
                user_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                    "verify_password": user_fake.password,
                    "name": user_fake.name,
                    "email": user_fake.email,
                    "add_user_to_default_group": False,
                }
                async with get_client(manager.app) as ac:
                    response = await ac.post("/user/register", json=user_data)
                self.assertEqual(response.status_code, 200)
                user = response.json()
                users.append(user)

                # Login as user
                login_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                }
                async with get_client(manager.app) as ac:
                    response = await ac.post("/user/login", json=login_data)
                self.assertEqual(response.status_code, 200)
                user_tokens.append(response.json()["token"])

            # Test that users cannot create groups before adding to admin group
            for token in user_tokens:
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {token}"}
                ) as ac:
                    test_group_data = {
                        "group_name": f"test_group_{uuid4().hex[:8]}",
                        "description": "Test",
                        "permissions": [],
                        "add_creator_to_group": False,
                    }
                    response = await ac.post("/group/", json=test_group_data)
                    self.assertEqual(response.status_code, 401)  # Access denied

            # Add users to admin group and verify membership
            for user in users:
                assoc_data = {
                    "group_id": group_id,
                    "user_id": user["id"],
                }
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {admin_token}"}
                ) as ac:
                    response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

                # Verify user is in admin group
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {admin_token}"}
                ) as ac:
                    response = await ac.get(
                        f"/group/contains?group_id={group_id}&user_id={user['id']}"
                    )
                    self.assertEqual(response.json(), True)
                    self.assertEqual(response.status_code, 200)

            # Test that users can now create groups
            for token in user_tokens:
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {token}"}
                ) as ac:
                    test_group_data = {
                        "group_name": f"test_group_{uuid4().hex[:8]}",
                        "description": "Test",
                        "permissions": [],
                        "add_creator_to_group": False,
                    }
                    response = await ac.post("/group/", json=test_group_data)
                    self.assertEqual(response.status_code, 200)

    async def test_bank_transfers(self):
        """
        Test bank transfers by setting up users with all permissions, creating currencies,
        performing transfers, checking balances and ledgers, and testing errors.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user
            admin_fake = gen_user()
            admin_data = {
                "username": admin_fake.username,
                "password": admin_fake.password,
                "verify_password": admin_fake.password,
                "name": admin_fake.name,
                "email": admin_fake.email,
                "add_user_to_default_group": False,
            }
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/register", json=admin_data)
            self.assertEqual(response.status_code, 200)
            admin_user = response.json()
            admin_id = admin_user["id"]

            # Make the user an admin
            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Login as admin
            async with get_client(manager.app) as ac:
                login_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                }
                response = await ac.post("/user/login", json=login_data)
            self.assertEqual(response.status_code, 200)
            admin_token = response.json()["token"]

            # Create admin group with unique name
            unique_group_name = f"admins_{uuid4().hex[:8]}"
            group_data = {
                "group_name": unique_group_name,
                "description": "Group with all permissions",
                "permissions": [],
                "add_creator_to_group": True,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post("/group/", json=group_data)
            self.assertEqual(response.status_code, 200)
            group = response.json()
            group_id = group["id"]

            # change admin group description
            group_desc_data = {
                "group_name": unique_group_name,
                "description": "clown town",
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put("/group/desc", json=group_desc_data)
            self.assertEqual(response.status_code, 200)

            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(f"/group/desc?group_name={unique_group_name}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), "clown town")

            # Add all permissions to group
            perm_data = {
                "group_id": group_id,
                "permission_codes": list(range(1, PermissionCode.NUM_CODES)),
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post("/perms/", json=perm_data)
            self.assertEqual(response.status_code, 200)

            # Register two test users
            user1_fake = gen_user()
            user1_data = {
                "username": user1_fake.username,
                "password": user1_fake.password,
                "verify_password": user1_fake.password,
                "name": user1_fake.name,
                "email": user1_fake.email,
                "add_user_to_default_group": False,
            }
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/register", json=user1_data)
            self.assertEqual(response.status_code, 200)
            user1 = response.json()
            user1_id = user1["id"]

            user2_fake = gen_user()
            user2_data = {
                "username": user2_fake.username,
                "password": user2_fake.password,
                "verify_password": user2_fake.password,
                "name": user2_fake.name,
                "email": user2_fake.email,
                "add_user_to_default_group": False,
            }
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/register", json=user2_data)
            self.assertEqual(response.status_code, 200)
            user2 = response.json()
            user2_id = user2["id"]

            # Add users to admin group and verify membership
            for uid in [user1_id, user2_id]:
                assoc_data = {
                    "group_id": group_id,
                    "user_id": uid,
                }
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {admin_token}"}
                ) as ac:
                    response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

                # Verify user is in admin group
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {admin_token}"}
                ) as ac:
                    response = await ac.get(f"/group/contains", params=assoc_data)
                self.assertEqual(response.status_code, 200)

            # Login as users
            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user1_fake.username,
                        "password": user1_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user1_token = response.json()["token"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user2_fake.username,
                        "password": user2_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user2_token = response.json()["token"]

            # Use unique currency symbol
            unique_currency = f"USD_{uuid4().hex[:8]}"
            cur_desc = {
                "currency_symbol": unique_currency,
                "currency_desc": "US Dollar",
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put("/bank/currencies/description", json=cur_desc)
            self.assertEqual(response.status_code, 200)

            # Get __bank__ account id as admin
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get("/bank/account?account_name=__bank__")
            self.assertEqual(response.status_code, 200)
            bank_id = response.json()
            self.assertIsInstance(bank_id, int)  # Just verify it's an integer ID

            # Allow negative for __bank__
            allow_neg_data = {
                "account_name": "__bank__",
                "currency_symbol": unique_currency,
                "allow": True,
                "limit": "1000000",
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(
                    "/bank/accounts/allow_negative", json=allow_neg_data
                )
            self.assertEqual(response.status_code, 200)

            # Users accounts
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/account?account_name={user1_fake.username}_bank"
                )
            self.assertEqual(response.status_code, 200)
            acc1_id = response.json()
            self.assertIsInstance(acc1_id, int)  # Just verify it's an integer ID

            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user2_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/account?account_name={user2_fake.username}_bank"
                )
            self.assertEqual(response.status_code, 200)
            acc2_id = response.json()
            self.assertIsInstance(acc2_id, int)  # Just verify it's an integer ID

            # Admin transfers initial funds from __bank__ to user1
            transfer_data = {
                "from_account_id": bank_id,
                "to_account_id": acc1_id,
                "amount": "100.00",
                "currency_symbol": unique_currency,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post("/bank/transfer", json=transfer_data)
            self.assertEqual(response.status_code, 200)

            # Check balances
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/balance?account_id={acc1_id}&currency_symbol={unique_currency}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("100.00"))

                response = await ac.get(
                    f"/bank/balance?account_id={bank_id}&currency_symbol={unique_currency}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("-100.00"))

            # User1 transfers to user2
            transfer_data = {
                "from_account_id": acc1_id,
                "to_account_id": acc2_id,
                "amount": "50.00",
                "currency_symbol": unique_currency,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.post("/bank/transfer", json=transfer_data)
            self.assertEqual(response.status_code, 200)

            # Check balances after transfer
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/balance?account_id={acc1_id}&currency_symbol={unique_currency}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("50.00"))

                response = await ac.get(
                    f"/bank/balance?account_id={acc2_id}&currency_symbol={unique_currency}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("50.00"))

            # Check ledger for user1
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/ledger?account_id={acc1_id}&currency_symbol={unique_currency}"
                )
            self.assertEqual(response.status_code, 200)
            ledger = response.json()
            self.assertEqual(len(ledger), 2)
            self.assertEqual(Decimal(ledger[0]["amount"]), Decimal("100.00"))
            self.assertTrue(ledger[0]["is_credit"])
            self.assertEqual(Decimal(ledger[1]["amount"]), Decimal("50.00"))
            self.assertFalse(ledger[1]["is_credit"])

            # Test error: transfer more than balance
            transfer_data = {
                "from_account_id": acc1_id,
                "to_account_id": acc2_id,
                "amount": "100.00",
                "currency_symbol": unique_currency,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.post("/bank/transfer", json=transfer_data)
            self.assertEqual(
                response.status_code, 400
            )  # Bad Request, insufficient funds

            # Test disable account and try transfer
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(f"/bank/accounts/disable?account_id={acc1_id}")
            self.assertEqual(response.status_code, 200)

            transfer_data = {
                "from_account_id": acc1_id,
                "to_account_id": acc2_id,
                "amount": "10.00",
                "currency_symbol": unique_currency,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.post("/bank/transfer", json=transfer_data)
            self.assertEqual(response.status_code, 401)  # Access denied

            # Re-enable
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(f"/bank/accounts/enable?account_id={acc1_id}")
            self.assertEqual(response.status_code, 200)

            transfer_data = {
                "from_account_id": acc1_id,
                "to_account_id": acc2_id,
                "amount": "10.00",
                "currency_symbol": unique_currency,
            }
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.post("/bank/transfer", json=transfer_data)
            self.assertEqual(response.status_code, 200)  # ok

    async def test_auth_sessions(self):
        """
        Test getting authorized sessions via /auth/sessions.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"]
                session_uuid = retval["session_uuid"]
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.get("/auth/sessions?verified_only=true")

            # then
            self.assertEqual(response.status_code, 200)
            sessions = response.json()
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["uuid"], session_uuid)
            self.assertEqual(sessions[0]["hashed_secret"], hash(self._app._jwt_secret))

    async def test_auth_deactivate_own_session(self):
        """
        Test deactivating own session via /auth/deactivate.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)
                retval = response.json()
                token = retval["token"]
                session_uuid = retval["session_uuid"]
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.post(
                    "/auth/deactivate", json={"session_uuid": session_uuid}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()["message"], "Session deactivated successfully"
                )

                # Verify deactivation by trying to use the token
                response = await ac.get("/auth/sessions")
                self.assertEqual(response.status_code, 401)

    async def test_auth_deactivate_other_session_as_user(self):
        """
        Test attempting to deactivate another user's session as a regular user (should fail).
        """
        # with
        user1_fake = gen_user()
        user2_fake = gen_user()

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                u1 = await register_user(
                    session,
                    user1_fake.username,
                    user1_fake.password,
                    user1_fake.password,
                    user1_fake.name,
                    user1_fake.email,
                )
                u2 = await register_user(
                    session,
                    user2_fake.username,
                    user2_fake.password,
                    user2_fake.password,
                    user2_fake.name,
                    user2_fake.email,
                )

                # Group setup must run inside the get_session context so the
                # session stays bound to the system root principal (id 0). Once
                # the context exits, get_session deletes session.__user_id and
                # fail-closed authz (authorize_database_session) denies these
                # admin operations with "no user bound to session".
                g1 = await create_group(session, f"admins_{uuid4().hex[:8]}")
                g2 = await create_group(session, f"users_{uuid4().hex[:8]}")
                await add_user_to_group(session, g1.id, u1.id)
                await add_group_permission(session, g1.id, PermissionGroups.admin)
                await add_user_to_group(session, g2.id, u2.id)
                await add_group_permission(session, g2.id, PermissionGroups.user)

            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user1_fake.username,
                        "password": user1_fake.password,
                    },
                )
                user1_token = response.json()["token"]
                user1_session_uuid = response.json()["session_uuid"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user2_fake.username,
                        "password": user2_fake.password,
                    },
                )
                user2_session_uuid = response.json()["session_uuid"]
                user2_token = response.json()["token"]

            # when
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(user2_token)}
            ) as ac:
                response = await ac.post(
                    "/auth/deactivate", json={"session_uuid": user1_session_uuid}
                )

            # then
            self.assertEqual(response.status_code, 401)  # Access denied

            # when
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(user1_token)}
            ) as ac:
                response = await ac.post(
                    "/auth/deactivate", json={"session_uuid": user2_session_uuid}
                )

            # then
            self.assertEqual(response.status_code, 200)  # admin can do it

            # Verify user2 session deactivated
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(user2_token)}
            ) as ac:
                response = await ac.get("/auth/sessions")
                self.assertEqual(response.status_code, 401)  # session deactivated

            # Verify user1 session still active
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(user1_token)}
            ) as ac:
                response = await ac.get("/auth/sessions")
                self.assertEqual(response.status_code, 200)

    async def test_auth_deactivate_other_session_as_admin(self):
        """
        Test deactivating another user's session as admin.
        """
        # with
        admin_fake = gen_user()
        user_fake = gen_user()

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                admin = await register_user(
                    session,
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                )
                await make_user_admin(session, admin.id)
                await register_user(
                    session,
                    user_fake.username,
                    user_fake.password,
                    user_fake.password,
                    user_fake.name,
                    user_fake.email,
                )
            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user_fake.username,
                        "password": user_fake.password,
                    },
                )
                user_session_uuid = response.json()["session_uuid"]
                user_token = response.json()["token"]
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(admin_token)}
            ) as ac:
                response = await ac.post(
                    "/auth/deactivate", json={"session_uuid": user_session_uuid}
                )
                self.assertEqual(response.status_code, 200)

            # Verify deactivation
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(user_token)}
            ) as ac:
                response = await ac.get("/auth/sessions")
                self.assertEqual(response.status_code, 401)

    async def test_auth_deactivate_invalid_session(self):
        """
        Test deactivating an invalid session UUID.
        """
        # with
        fakeuser = gen_user()
        username = fakeuser.username
        password = fakeuser.password
        name = fakeuser.name
        email = fakeuser.email
        invalid_uuid = str(uuid.uuid4())

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                await register_user(session, username, password, password, name, email)
            async with get_client(manager.app) as ac:
                data = {
                    "username": username,
                    "password": password,
                }
                response = await ac.post("/user/login", json=data)
                token = response.json()["token"]
            async with get_client(
                manager.app, headers={"Authorization": "Bearer {}".format(token)}
            ) as ac:
                response = await ac.post(
                    "/auth/deactivate", json={"session_uuid": invalid_uuid}
                )

            # then
            self.assertEqual(
                response.status_code, 400
            )  # Bad Request for unknown session

    async def test_site_logo_get(self):
        """
        Test getting the site logo URL (no auth required).
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/logo")
            self.assertEqual(response.status_code, 200)
            # Default logo path
            self.assertIn("/static/img/", response.json())

    async def test_site_logo_small_get(self):
        """
        Test getting the small site logo URL (no auth required).
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/logo/small")
            self.assertEqual(response.status_code, 200)
            # Default small logo path
            self.assertIn("/static/img/", response.json())

    async def test_site_logo_set_without_permission(self):
        """
        Test that setting the site logo requires permission.
        """
        # with
        admin_fake = gen_user()
        user_fake = gen_user()

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin (first user) and create a group to activate permission system
            async with get_client(manager.app) as ac:
                admin_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=admin_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                login_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                }
                response = await ac.post("/user/login", json=login_data)
                admin_token = response.json()["token"]

            # Create a group to activate the permission system with unique name
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                unique_group_name = f"admins_{uuid4().hex[:8]}"
                group_data = {
                    "group_name": unique_group_name,
                    "description": "Admin group",
                    "permissions": [],
                    "add_creator_to_group": True,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)

            # Register regular user
            async with get_client(manager.app) as ac:
                user_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                    "verify_password": user_fake.password,
                    "name": user_fake.name,
                    "email": user_fake.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=user_data)
                self.assertEqual(response.status_code, 200)

                login_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                }
                response = await ac.post("/user/login", json=login_data)
                user_token = response.json()["token"]

            # Try to set logo without permission (as regular user)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user_token}"}
            ) as ac:
                response = await ac.put("/site/logo", json={"url": "/new/logo.png"})

            # then
            self.assertEqual(response.status_code, 401)  # Access denied

    async def test_site_logo_set_with_permission(self):
        """
        Test setting the site logo with proper permission.
        """
        # with
        fakeuser = gen_user()
        new_logo_url = "/custom/logo.png"

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin (first user)
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Create group with SiteLogoSet permission using unique name
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                unique_group_name = f"site_admins_{uuid4().hex[:8]}"
                group_data = {
                    "group_name": unique_group_name,
                    "description": "Site administrators",
                    "permissions": [],
                    "add_creator_to_group": True,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)
                group_id = response.json()["id"]

                # Add SiteLogoSet permission
                perm_data = {
                    "group_id": group_id,
                    "permission_codes": [PermissionCode.SiteLogoSet],
                }
                response = await ac.post("/perms/", json=perm_data)
                self.assertEqual(response.status_code, 200)

                # Now set the logo
                response = await ac.put("/site/logo", json={"url": new_logo_url})
                self.assertEqual(response.status_code, 200)

                # Verify the logo was set
                response = await ac.get("/site/logo")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), new_logo_url)

    async def test_login_hero_file_get(self):
        """
        Test getting the login hero file ID (no auth required, None by default).
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/login-hero/file")
            self.assertEqual(response.status_code, 200)
            # No hero configured by default
            self.assertIsNone(response.json())

    async def test_login_hero_file_set_without_permission(self):
        """
        Test that setting the login hero file requires permission.
        """
        # with
        admin_fake = gen_user()
        user_fake = gen_user()

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin (first user) and create a group to activate permission system
            async with get_client(manager.app) as ac:
                admin_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=admin_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                login_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                }
                response = await ac.post("/user/login", json=login_data)
                admin_token = response.json()["token"]

            # Create a group to activate the permission system with unique name
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                unique_group_name = f"admins_{uuid4().hex[:8]}"
                group_data = {
                    "group_name": unique_group_name,
                    "description": "Admin group",
                    "permissions": [],
                    "add_creator_to_group": True,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)

            # Register regular user
            async with get_client(manager.app) as ac:
                user_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                    "verify_password": user_fake.password,
                    "name": user_fake.name,
                    "email": user_fake.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=user_data)
                self.assertEqual(response.status_code, 200)

                login_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                }
                response = await ac.post("/user/login", json=login_data)
                user_token = response.json()["token"]

            # Try to set login hero without permission (as regular user)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user_token}"}
            ) as ac:
                response = await ac.put("/site/login-hero/file", json={"file_id": 1})

            # then
            self.assertEqual(response.status_code, 401)  # Access denied

    async def test_login_hero_file_set_with_permission(self):
        """
        Test setting the login hero file with proper permission (SiteSettingSet).
        """
        # with
        fakeuser = gen_user()

        # when
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin (first user)
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Create group with SiteSettingSet permission using unique name
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                unique_group_name = f"site_admins_{uuid4().hex[:8]}"
                group_data = {
                    "group_name": unique_group_name,
                    "description": "Site administrators",
                    "permissions": [],
                    "add_creator_to_group": True,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)
                group_id = response.json()["id"]

                # Add SiteSettingSet permission
                perm_data = {
                    "group_id": group_id,
                    "permission_codes": [PermissionCode.SiteSettingSet],
                }
                response = await ac.post("/perms/", json=perm_data)
                self.assertEqual(response.status_code, 200)

                # Clearing the hero (file_id=None) is permitted and skips file
                # validation, so it exercises the permission gate cleanly.
                response = await ac.put("/site/login-hero/file", json={"file_id": None})
                self.assertEqual(response.status_code, 200)

                # Verify it reads back as unset
                response = await ac.get("/site/login-hero/file")
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.json())

    async def test_login_hero_url_set_and_site_info(self):
        """
        Set the login hero as a URL string with SiteSettingSet permission; it
        reads back and surfaces in /social/site-info. The string URL is the
        reliable hero path where object storage exposes no public file URL.
        """
        fakeuser = gen_user()
        hero_url = "https://cdn.example.com/cyberangel-hero.jpg"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": False,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                unique_group_name = f"site_admins_{uuid4().hex[:8]}"
                response = await ac.post(
                    "/group/",
                    json={
                        "group_name": unique_group_name,
                        "description": "Site administrators",
                        "permissions": [],
                        "add_creator_to_group": True,
                    },
                )
                self.assertEqual(response.status_code, 200)
                group_id = response.json()["id"]

                response = await ac.post(
                    "/perms/",
                    json={
                        "group_id": group_id,
                        "permission_codes": [PermissionCode.SiteSettingSet],
                    },
                )
                self.assertEqual(response.status_code, 200)

                # set the hero URL
                response = await ac.put("/site/login-hero/url", json={"url": hero_url})
                self.assertEqual(response.status_code, 200)

                # reads back
                response = await ac.get("/site/login-hero/url")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), hero_url)

                # surfaces in the public site-info (no auth needed)
                response = await ac.get("/social/site-info")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json().get("login_hero_url"), hero_url)

                # clearing with an explicit null is supported (Body(None))
                response = await ac.put("/site/login-hero/url", json={"url": None})
                self.assertEqual(response.status_code, 200)
                response = await ac.get("/site/login-hero/url")
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.json())

    async def test_first_user_in_admin_group(self):
        """
        Test that the first registered user is automatically added to the admin
        group.

        This test must run against an *isolated* database so that the registered
        user really is the first user (id=1). The rest of TestAPI shares a
        session-scoped database via the TXWTF_API_DB_URL env var, so by the time
        this test runs the autoincrement has long passed 1. We swap the default
        app out for one bound to a fresh per-test SQLite file, then dispose and
        delete it on exit.
        """
        # Replace the app/engine created by asyncSetUp with one bound to a
        # fresh SQLite file so this user really is the first user (id=1).
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        tmp_dir = tempfile.mkdtemp(prefix="txwtf-test-first-user-")
        db_path = os.path.join(tmp_dir, f"first_user_{uuid.uuid4().hex}.db")
        isolated_db_url = f"sqlite+aiosqlite:///{db_path}"
        self._app = create_app(db_url=isolated_db_url)

        try:
            # with
            fakeuser = gen_user()

            # when
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                # Register first user
                async with get_client(manager.app) as ac:
                    reg_data = {
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                        "verify_password": fakeuser.password,
                        "name": fakeuser.name,
                        "email": fakeuser.email,
                        "add_user_to_default_group": False,
                    }
                    response = await ac.post("/user/register", json=reg_data)
                    self.assertEqual(response.status_code, 200)
                    user_id = response.json()["id"]
                    # The isolated database guarantees this is the very first
                    # user; if not, something is wrong with the fixture.
                    self.assertEqual(
                        user_id,
                        1,
                        "First registered user against an isolated DB must "
                        f"have id=1 (got id={user_id}).",
                    )

                    # Login
                    login_data = {
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    }
                    response = await ac.post("/user/login", json=login_data)
                    token = response.json()["token"]

                # Check groups the user belongs to
                async with get_client(
                    manager.app, headers={"Authorization": f"Bearer {token}"}
                ) as ac:
                    response = await ac.get(f"/user/groups?user_id={user_id}")
                    self.assertEqual(response.status_code, 200)
                    groups = response.json()

                    # Verify user is in at least one group (the admin group)
                    self.assertGreater(len(groups), 0)

                    # Find the admin group (should be named "root" by default)
                    admin_group = None
                    for group in groups:
                        if group["name"] == "root":
                            admin_group = group
                            break

                    self.assertIsNotNone(
                        admin_group, "User should be in the 'root' admin group"
                    )

                    # Verify the admin group was created and has all permissions
                    response = await ac.get("/site/admin_group")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), "root")

                    # Verify we can create groups (which requires GroupCreate permission)
                    # This confirms the admin group has full permissions
                    test_group_data = {
                        "group_name": "test_group",
                        "description": "Test group",
                        "permissions": [],
                        "add_creator_to_group": False,
                    }
                    response = await ac.post("/group/", json=test_group_data)
                    self.assertEqual(response.status_code, 200)
        finally:
            # Best-effort cleanup of the isolated DB file. asyncTearDown will
            # dispose the engine attached to self._app.
            try:
                if os.path.exists(db_path):
                    os.unlink(db_path)
                if os.path.isdir(tmp_dir):
                    os.rmdir(tmp_dir)
            except OSError:
                pass

    async def test_site_settings_default_avatar(self):
        """
        Test the default avatar get/set endpoints.
        """
        new_url = "/static/img/new_avatar.png"
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register first user (admin)
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Test get (public)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/default_avatar")
                self.assertEqual(response.status_code, 200)

            # Test set (requires admin)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put("/site/default_avatar", json={"url": new_url})
                self.assertEqual(response.status_code, 200)

                response = await ac.get("/site/default_avatar")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), new_url)

    async def test_site_settings_password_min_length(self):
        """
        Test the password min length get/set endpoints.
        """
        new_length = 12
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            # Test get (public)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/password/min_length")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), 8)  # default

            # Test set (requires admin)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put(
                    "/site/password/min_length", json={"length": new_length}
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.get("/site/password/min_length")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), new_length)

    async def test_site_settings_default_user_group(self):
        """
        Test the default user group get/set endpoints.
        """
        new_group = "new_user_group"
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            # Test get (public)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/default_user_group")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "user")  # default

            # Test set (requires admin)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put(
                    "/site/default_user_group", json={"group_name": new_group}
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.get("/site/default_user_group")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), new_group)

    async def test_site_generic_settings(self):
        """
        Test the generic get/set settings endpoints.
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            # Test set and get generic setting (requires admin)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set a nested setting
                response = await ac.put(
                    "/site/setting",
                    json={"key": "custom.test.setting", "value": "test_value"},
                )
                self.assertEqual(response.status_code, 200)

                # Get the setting back
                response = await ac.get("/site/setting?key=custom.test.setting")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "test_value")

    async def test_ui_feed_page_size_setting_round_trip(self):
        """Regression for #295 / PR #91.

        The frontend's `loadFeedPageSize` does GET /site/setting with
        key=ui.feed_page_size to let admins tune the feed preload count
        without a deploy. This test pins both ends of the contract:
        - the GET endpoint returns the default when nothing is stored,
        - PUT persists the value and a subsequent GET returns it as a string.
        (Client-side caps the result to (0, 100]; backend stores anything.)
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/register",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                        "verify_password": fakeuser.password,
                        "name": fakeuser.name,
                        "email": fakeuser.email,
                    },
                )
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get(
                    "/site/setting?key=ui.feed_page_size&default=20"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "20")

                response = await ac.put(
                    "/site/setting",
                    json={"key": "ui.feed_page_size", "value": "40"},
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.get("/site/setting?key=ui.feed_page_size")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "40")

    async def test_site_settings_unauthorized(self):
        """
        Test that set endpoints require authentication.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # All these should fail without auth (401 for missing token, 403 for permission denied)
                response = await ac.put(
                    "/site/default_avatar", json={"url": "/test.png"}
                )
                self.assertIn(response.status_code, [401, 403])

                response = await ac.put(
                    "/site/password/min_length", json={"length": 10}
                )
                self.assertIn(response.status_code, [401, 403])

                response = await ac.put(
                    "/site/default_user_group", json={"group_name": "test"}
                )
                self.assertIn(response.status_code, [401, 403])

    async def test_site_password_settings_all(self):
        """
        Test all password-related settings endpoints.
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                # Test special symbols
                response = await ac.get("/site/password/special_symbols")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "$@#%")

                response = await ac.put(
                    "/site/password/special_symbols", json={"symbols": "!@#$"}
                )
                self.assertEqual(response.status_code, 200)

                # Test max length
                response = await ac.get("/site/password/max_length")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), 64)

                response = await ac.put(
                    "/site/password/max_length", json={"length": 128}
                )
                self.assertEqual(response.status_code, 200)

                # Test enabled flags
                for endpoint in [
                    "special_symbols_enabled",
                    "min_length_enabled",
                    "max_length_enabled",
                    "digit_enabled",
                    "upper_enabled",
                    "lower_enabled",
                ]:
                    response = await ac.get(f"/site/password/{endpoint}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), 1)  # default enabled

                    response = await ac.put(
                        f"/site/password/{endpoint}", json={"enabled": 0}
                    )
                    self.assertEqual(response.status_code, 200)

                    response = await ac.get(f"/site/password/{endpoint}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), 0)

    async def test_site_email_validate_deliverability(self):
        """
        Test the email validate deliverability get/set endpoints.
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            # Test get (public)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/email_validate_deliverability")
                self.assertEqual(response.status_code, 200)

            # Test set (requires admin)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put(
                    "/site/email_validate_deliverability", json={"enabled": 0}
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.get("/site/email_validate_deliverability")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), 0)

    async def test_system_log_read_without_permission(self):
        """
        Test that regular users without permissions cannot read system logs.

        Note: We use the core register_user directly with add_user_to_default_group=False
        to create a user with no group memberships for this security test.
        Default user group now has SystemLogReadSelf, so we need a user without it.
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register user (this is user 1, gets admin permissions)
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                await ac.post("/user/register", json=reg_data)

            # Register a second user directly via core function WITHOUT adding to default group
            # This simulates a user with no permissions (edge case for security testing)
            fakeuser2 = gen_user()
            async with get_session(self._app._engine) as session:
                await register_user(
                    session,
                    fakeuser2.username,
                    fakeuser2.password,
                    fakeuser2.password,
                    fakeuser2.name,
                    fakeuser2.email,
                    add_user_to_default_group=False,  # No default group = no permissions
                )

            # Login as second user
            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser2.username,
                        "password": fakeuser2.password,
                    },
                )
                token2 = response.json()["token"]

            # Try to read logs without permission - should fail
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token2}"}
            ) as ac:
                response = await ac.get("/logs/")
                self.assertEqual(response.status_code, 401)  # Access denied

    async def test_system_log_read_with_permission(self):
        """
        Test that users with SystemLogRead permission can read all system logs.
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register admin user (first user gets all permissions)
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                await ac.post("/user/register", json=reg_data)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            # Read logs with admin permission - should succeed
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/logs/")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("entries", data)
                self.assertIn("total_count", data)
                self.assertIn("limit", data)
                self.assertIn("offset", data)
                # Should have some entries from registration and login
                self.assertGreater(data["total_count"], 0)

    async def test_system_log_pagination(self):
        """
        Test system log pagination parameters.
        """
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register admin user
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                await ac.post("/user/register", json=reg_data)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            # Test with limit=5
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/logs/?limit=5&offset=0")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["limit"], 5)
                self.assertEqual(data["offset"], 0)
                self.assertLessEqual(len(data["entries"]), 5)

    async def test_system_log_time_window(self):
        """
        GET /logs/?from=...&to=... bounds entries and the total by event_time.
        """
        from datetime import datetime, timedelta, timezone

        fakeuser = gen_user()

        def iso(t):
            return t.strftime("%Y-%m-%dT%H:%M:%SZ")

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                await ac.post(
                    "/user/register",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                        "verify_password": fakeuser.password,
                        "name": fakeuser.name,
                        "email": fakeuser.email,
                    },
                )
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": fakeuser.username,
                        "password": fakeuser.password,
                    },
                )
                token = response.json()["token"]

            now = datetime.now(timezone.utc)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                # The registration and login just now are in the last hour.
                response = await ac.get(
                    f"/logs/?from={iso(now - timedelta(hours=1))}"
                    f"&to={iso(now + timedelta(minutes=5))}"
                )
                self.assertEqual(response.status_code, 200)
                recent = response.json()
                self.assertGreater(recent["total_count"], 0)
                self.assertEqual(recent["total_count"], len(recent["entries"]))

                # Nothing before a day ago, nothing in the future.
                for query in (
                    f"to={iso(now - timedelta(days=1))}",
                    f"from={iso(now + timedelta(hours=1))}",
                ):
                    response = await ac.get(f"/logs/?{query}")
                    self.assertEqual(response.status_code, 200, query)
                    self.assertEqual(response.json()["total_count"], 0, query)
                    self.assertEqual(response.json()["entries"], [], query)

    async def test_system_log_read_self_only(self):
        """
        Test that users with SystemLogReadSelf permission can only read their own logs.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user first
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Create a group with only SystemLogReadSelf permission
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                group_data = {
                    "group_name": "self_log_readers",
                    "description": "Can only read own logs",
                    "permissions": [PermissionCode.SystemLogReadSelf],
                    "add_creator_to_group": False,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)
                group_id = response.json()["id"]

            # Register a second user with SystemLogReadSelf only
            user_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": user_fake.username,
                    "password": user_fake.password,
                    "verify_password": user_fake.password,
                    "name": user_fake.name,
                    "email": user_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                user_id = response.json()["id"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user_fake.username,
                        "password": user_fake.password,
                    },
                )
                user_token = response.json()["token"]

            # Add user to self_log_readers group
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                assoc_data = {"group_id": group_id, "user_id": user_id}
                response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

            # User can now read logs (only their own)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user_token}"}
            ) as ac:
                response = await ac.get("/logs/")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                # All entries should belong to this user
                for entry in data["entries"]:
                    self.assertEqual(entry["user_id"], user_id)

    async def test_user_list_without_permission(self):
        """
        Test that reading user list requires UserListRead permission.

        Note: We use the core register_user directly with add_user_to_default_group=False
        to create a user with no group memberships for this security test.
        Default user group now has UserListReadAsGroup, so we need a user without it.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register first user (admin - has all permissions)
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                await ac.post("/user/register", json=reg_data)

            # Register second user directly via core function WITHOUT adding to default group
            # This simulates a user with no permissions (edge case for security testing)
            user_fake = gen_user()
            async with get_session(self._app._engine) as session:
                await register_user(
                    session,
                    user_fake.username,
                    user_fake.password,
                    user_fake.password,
                    user_fake.name,
                    user_fake.email,
                    add_user_to_default_group=False,  # No default group = no permissions
                )

            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user_fake.username,
                        "password": user_fake.password,
                    },
                )
                token = response.json()["token"]

            # Try to read user list - should be denied
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/user/list")
                self.assertEqual(response.status_code, 401)

    async def test_user_list_with_permission(self):
        """
        Test that reading user list works with UserListRead permission.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user (gets UserListRead via site_admin)
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                await ac.post("/user/register", json=reg_data)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Read user list - should succeed
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get("/user/list")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("users", data)
                self.assertIn("total_count", data)
                self.assertGreaterEqual(len(data["users"]), 1)
                # Check that the response contains expected fields
                user = data["users"][0]
                self.assertIn("id", user)
                self.assertIn("username", user)
                self.assertIn("email", user)
                self.assertIn("name", user)
                self.assertIn("enabled", user)

    async def test_user_list_pagination(self):
        """
        Test that user list pagination works correctly.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user first
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                await ac.post("/user/register", json=reg_data)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Create additional users for pagination testing
            for i in range(5):
                user_fake = gen_user()
                async with get_client(manager.app) as ac:
                    reg_data = {
                        "username": user_fake.username,
                        "password": user_fake.password,
                        "verify_password": user_fake.password,
                        "name": user_fake.name,
                        "email": user_fake.email,
                    }
                    await ac.post("/user/register", json=reg_data)

            # Test with small limit
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get("/user/list?limit=2&offset=0")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(len(data["users"]), 2)
                self.assertGreaterEqual(data["total_count"], 6)
                self.assertEqual(data["limit"], 2)
                self.assertEqual(data["offset"], 0)

                # Get next page
                response = await ac.get("/user/list?limit=2&offset=2")
                self.assertEqual(response.status_code, 200)
                data2 = response.json()
                self.assertEqual(len(data2["users"]), 2)
                # Users should be different
                self.assertNotEqual(data["users"][0]["id"], data2["users"][0]["id"])

    async def test_user_list_filters(self):
        """
        Test that user list filters work correctly.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user first
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": "AdminFilterTest",
                    "email": "admin@filtertest.com",
                }
                await ac.post("/user/register", json=reg_data)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Create a user with specific attributes for filtering
            test_user = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": "filteruser123",
                    "password": test_user.password,
                    "verify_password": test_user.password,
                    "name": "Filter Test Name",
                    "email": "filter@specific-domain.com",
                }
                response = await ac.post("/user/register", json=reg_data)
                filter_user_id = response.json()["id"]

            # Test username filter
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get("/user/list?username=filteruser")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertGreaterEqual(len(data["users"]), 1)
                found = any(u["username"] == "filteruser123" for u in data["users"])
                self.assertTrue(found)

            # Test name filter
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get("/user/list?name=Filter%20Test")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertGreaterEqual(len(data["users"]), 1)

            # Test email domain filter
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get("/user/list?email_domain=specific-domain.com")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertGreaterEqual(len(data["users"]), 1)
                found = any(u["id"] == filter_user_id for u in data["users"])
                self.assertTrue(found)

    async def test_user_profile_read(self):
        """
        Test reading a user's profile.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user (gets UserListRead)
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Read own profile
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(f"/user/profile/{admin_id}")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["id"], admin_id)
                self.assertEqual(data["username"], admin_fake.username)
                self.assertEqual(data["email"], admin_fake.email)
                self.assertIn("groups", data)
                self.assertIsInstance(data["groups"], list)

    async def test_user_profile_without_permission(self):
        """
        Test that reading a user profile requires UserListRead permission.

        Note: We use the core register_user directly with add_user_to_default_group=False
        for the test user to ensure they have no group memberships (and thus no permissions).
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register first user (will be admin)
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            # Register second user directly via core function WITHOUT adding to default group
            # This simulates a user with no permissions (edge case for security testing)
            user_fake = gen_user()
            async with get_session(self._app._engine) as session:
                await register_user(
                    session,
                    user_fake.username,
                    user_fake.password,
                    user_fake.password,
                    user_fake.name,
                    user_fake.email,
                    add_user_to_default_group=False,  # No default group = no permissions
                )

            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user_fake.username,
                        "password": user_fake.password,
                    },
                )
                user_token = response.json()["token"]

            # Try to read admin's profile - should fail (no UserListReadAsGroup permission)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user_token}"}
            ) as ac:
                response = await ac.get(f"/user/profile/{admin_id}")
                self.assertEqual(response.status_code, 401)

    async def test_user_list_as_group(self):
        """
        Test that users with UserListReadAsGroup can only see users in shared groups.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user first (gets all permissions)
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Create a group for testing with UserListReadAsGroup permission
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                group_data = {
                    "group_name": "test_shared_group",
                    "description": "Test shared group",
                    "permissions": [
                        PermissionCode.UserListReadAsGroup,
                        PermissionCode.UserReadGroups,
                    ],
                    "add_creator_to_group": False,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)
                test_group_id = response.json()["id"]

            # Register user1 and add to group
            user1_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": user1_fake.username,
                    "password": user1_fake.password,
                    "verify_password": user1_fake.password,
                    "name": user1_fake.name,
                    "email": user1_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                user1_id = response.json()["id"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user1_fake.username,
                        "password": user1_fake.password,
                    },
                )
                user1_token = response.json()["token"]

            # Register user2 and add to same group
            user2_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": user2_fake.username,
                    "password": user2_fake.password,
                    "verify_password": user2_fake.password,
                    "name": user2_fake.name,
                    "email": user2_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                user2_id = response.json()["id"]

            # Register user3 NOT in ANY shared group with user1/user2.
            # Create via core function without default group to ensure isolation.
            user3_fake = gen_user()
            async with get_session(self._app._engine) as session:
                user3 = await register_user(
                    session,
                    user3_fake.username,
                    user3_fake.password,
                    user3_fake.password,
                    user3_fake.name,
                    user3_fake.email,
                    add_user_to_default_group=False,  # Not in default group = isolated
                )
                user3_id = user3.id

            # Create a separate group for user3
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                group_data = {
                    "group_name": "user3_group",
                    "description": "User3's group",
                    "permissions": [],
                    "add_creator_to_group": False,
                }
                response = await ac.post("/group/", json=group_data)
                user3_group_id = response.json()["id"]

                # Add user3 to their own group
                assoc_data = {"group_id": user3_group_id, "user_id": user3_id}
                await ac.post("/group/user", json=assoc_data)

            # Add user1 and user2 to the shared group
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                assoc_data = {"group_id": test_group_id, "user_id": user1_id}
                response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

                assoc_data = {"group_id": test_group_id, "user_id": user2_id}
                response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

            # User1 should be able to list users (has UserListReadAsGroup via test_shared_group)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.get("/user/list")
                self.assertEqual(response.status_code, 200)
                data = response.json()

                # User1 should see themselves and user2 (shared group)
                user_ids = [u["id"] for u in data["users"]]
                self.assertIn(user1_id, user_ids)
                self.assertIn(user2_id, user_ids)
                # User1 should NOT see user3 (not in shared group) or admin (not in shared group)
                self.assertNotIn(user3_id, user_ids)
                # Admin may or may not be in the shared group depending on test setup

    async def test_user_profile_as_group(self):
        """
        Test that users with UserListReadAsGroup can only see profiles of users in shared groups.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user first
            admin_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                    "verify_password": admin_fake.password,
                    "name": admin_fake.name,
                    "email": admin_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                admin_token = response.json()["token"]

            # Create a group for testing with UserListReadAsGroup permission
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                group_data = {
                    "group_name": "profile_test_group",
                    "description": "Profile test group",
                    "permissions": [
                        PermissionCode.UserListReadAsGroup,
                        PermissionCode.UserReadGroups,
                    ],
                    "add_creator_to_group": False,
                }
                response = await ac.post("/group/", json=group_data)
                self.assertEqual(response.status_code, 200)
                test_group_id = response.json()["id"]

            # Register user1 and add to group
            user1_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": user1_fake.username,
                    "password": user1_fake.password,
                    "verify_password": user1_fake.password,
                    "name": user1_fake.name,
                    "email": user1_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                user1_id = response.json()["id"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user1_fake.username,
                        "password": user1_fake.password,
                    },
                )
                user1_token = response.json()["token"]

            # Register user2 and add to same group
            user2_fake = gen_user()
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": user2_fake.username,
                    "password": user2_fake.password,
                    "verify_password": user2_fake.password,
                    "name": user2_fake.name,
                    "email": user2_fake.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                user2_id = response.json()["id"]

            # Register user3 NOT in ANY shared group with user1/user2.
            # Create via core function without default group to ensure isolation.
            user3_fake = gen_user()
            async with get_session(self._app._engine) as session:
                user3 = await register_user(
                    session,
                    user3_fake.username,
                    user3_fake.password,
                    user3_fake.password,
                    user3_fake.name,
                    user3_fake.email,
                    add_user_to_default_group=False,  # Not in default group = isolated
                )
                user3_id = user3.id

            # Create a separate group for user3
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                group_data = {
                    "group_name": "user3_profile_group",
                    "description": "User3's group",
                    "permissions": [],
                    "add_creator_to_group": False,
                }
                response = await ac.post("/group/", json=group_data)
                user3_group_id = response.json()["id"]

                # Add user3 to their own group
                assoc_data = {"group_id": user3_group_id, "user_id": user3_id}
                await ac.post("/group/user", json=assoc_data)

            # Add user1 and user2 to the shared group
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                assoc_data = {"group_id": test_group_id, "user_id": user1_id}
                response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

                assoc_data = {"group_id": test_group_id, "user_id": user2_id}
                response = await ac.post("/group/user", json=assoc_data)
                self.assertEqual(response.status_code, 200)

            # User1 should be able to view user2's profile (shared group)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.get(f"/user/profile/{user2_id}")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["id"], user2_id)
                self.assertEqual(data["username"], user2_fake.username)

            # User1 should NOT be able to view user3's profile (not in shared group)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.get(f"/user/profile/{user3_id}")
                self.assertEqual(response.status_code, 401)

            # User1 should be able to view their own profile
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {user1_token}"}
            ) as ac:
                response = await ac.get(f"/user/profile/{user1_id}")
                self.assertEqual(response.status_code, 200)

    async def test_currency_decimal_precision_api(self):
        """Test currency decimal precision via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user
            admin_fake = gen_user()
            admin_data = {
                "username": admin_fake.username,
                "password": admin_fake.password,
                "verify_password": admin_fake.password,
                "name": admin_fake.name,
                "email": admin_fake.email,
            }
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/register", json=admin_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

            # Login as admin
            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                admin_token = response.json()["token"]

            # Create unique currency symbols for this test (uppercase letters and numbers only)
            unique_btc = f"BTC{uuid4().hex[:8].upper()}"
            unique_usd = f"USD{uuid4().hex[:8].upper()}"

            # Create currency with default precision (8)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post(
                    "/bank/currency",
                    json={
                        "symbol": unique_btc,
                        "description": "Bitcoin",
                        "max_issuance": "21000000",
                    },
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["symbol"], unique_btc)
                self.assertEqual(data["decimal_precision"], 8)

            # Create currency with custom precision
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post(
                    "/bank/currency",
                    json={
                        "symbol": unique_usd,
                        "description": "US Dollar",
                        "max_issuance": "100000000",
                        "decimal_precision": 2,
                    },
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["symbol"], unique_usd)
                self.assertEqual(data["decimal_precision"], 2)

            # Verify precision in currency details
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/currency/details?currency_symbol={unique_usd}"
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["decimal_precision"], 2)

                response = await ac.get(
                    f"/bank/currency/details?currency_symbol={unique_btc}"
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["decimal_precision"], 8)

            # Update precision
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(
                    "/bank/currency/decimal_precision",
                    json={
                        "currency_symbol": unique_btc,
                        "decimal_precision": 6,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Verify updated precision
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.get(
                    f"/bank/currency/details?currency_symbol={unique_btc}"
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["decimal_precision"], 6)

    async def test_currency_decimal_precision_validation_api(self):
        """Test currency decimal precision validation via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user
            admin_fake = gen_user()
            admin_data = {
                "username": admin_fake.username,
                "password": admin_fake.password,
                "verify_password": admin_fake.password,
                "name": admin_fake.name,
                "email": admin_fake.email,
            }
            async with get_client(manager.app) as ac:
                response = await ac.post("/user/register", json=admin_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

                # Make the user an admin
                async with get_session(self._app._engine) as session:
                    await make_user_admin(session, admin_id)

            # Login as admin
            async with get_client(manager.app) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": admin_fake.username,
                        "password": admin_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                admin_token = response.json()["token"]

            # Create unique symbols for this test (uppercase letters and numbers only)
            bad1_symbol = f"BAD1{uuid4().hex[:6].upper()}"
            bad2_symbol = f"BAD2{uuid4().hex[:6].upper()}"
            test_symbol = f"TST{uuid4().hex[:6].upper()}"

            # Try to create currency with invalid precision (negative)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post(
                    "/bank/currency",
                    json={
                        "symbol": bad1_symbol,
                        "description": "Bad Currency",
                        "max_issuance": "1000",
                        "decimal_precision": -1,
                    },
                )
                self.assertEqual(response.status_code, 422)

            # Try to create currency with invalid precision (too high)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post(
                    "/bank/currency",
                    json={
                        "symbol": bad2_symbol,
                        "description": "Bad Currency",
                        "max_issuance": "1000",
                        "decimal_precision": 19,
                    },
                )
                self.assertEqual(response.status_code, 422)

            # Create a valid currency for update tests
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.post(
                    "/bank/currency",
                    json={
                        "symbol": test_symbol,
                        "description": "Test Currency",
                        "max_issuance": "1000",
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Try to update with invalid precision (negative)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(
                    "/bank/currency/decimal_precision",
                    json={
                        "currency_symbol": test_symbol,
                        "decimal_precision": -1,
                    },
                )
                self.assertEqual(response.status_code, 422)

            # Try to update with invalid precision (too high)
            async with get_client(
                manager.app, headers={"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(
                    "/bank/currency/decimal_precision",
                    json={
                        "currency_symbol": test_symbol,
                        "decimal_precision": 19,
                    },
                )
                self.assertEqual(response.status_code, 422)


class TestFaviconEndpoint(unittest.IsolatedAsyncioTestCase):
    """Tests for the favicon and apple touch icon endpoints."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_favicon_default(self):
        """Test that favicon endpoint returns default icon when no logo is set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/favicon.ico")
                # Should return 200 with the default favicon
                self.assertIn(response.status_code, [200, 404])
                if response.status_code == 200:
                    self.assertIn(
                        response.headers.get("content-type", ""),
                        ["image/jpeg", "image/x-icon", "image/png"],
                    )

    async def test_apple_touch_icon_default(self):
        """Test that apple touch icon endpoint returns default icon when no logo is set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/apple-touch-icon.png")
                # Should return 200 with the default icon
                self.assertIn(response.status_code, [200, 404])
                if response.status_code == 200:
                    self.assertIn(
                        response.headers.get("content-type", ""),
                        ["image/jpeg", "image/png"],
                    )

    async def test_password_not_zeroed_by_user_list(self):
        """Regression test for password-zeroing bug.

        Browsing the user list (GET /user/list) used to blank every
        user's password in the database.  The root cause was that the
        API handler set ``user.password = ""`` on ORM-tracked objects to
        mask passwords in the JSON response, and a subsequent
        ``session.commit()`` inside ``get_setting_record()`` (called via
        avatar URL resolution) flushed the dirty objects to the DB.

        This test registers two users, hits the user list endpoint (which
        triggers the avatar-resolution → settings commit path), then
        verifies both users can still log in with their original passwords.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_a = gen_user()
            user_b = gen_user()
            async with get_client(manager.app) as ac:
                # Register two users
                for u in (user_a, user_b):
                    resp = await ac.post(
                        "/user/register",
                        json={
                            "username": u.username,
                            "password": u.password,
                            "verify_password": u.password,
                            "name": u.name,
                            "email": u.email,
                        },
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)

                # Log in as user_a to get a token for the list request
                login_resp = await ac.post(
                    "/user/login",
                    json={
                        "username": user_a.username,
                        "password": user_a.password,
                    },
                )
                self.assertEqual(login_resp.status_code, 200)
                token = login_resp.json()["token"]

                # Hit the user list endpoint — this used to zero passwords
                list_resp = await ac.get(
                    "/user/list",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(list_resp.status_code, 200)

                # Both users must still be able to log in
                for u in (user_a, user_b):
                    login_after = await ac.post(
                        "/user/login",
                        json={
                            "username": u.username,
                            "password": u.password,
                        },
                    )
                    self.assertEqual(
                        login_after.status_code,
                        200,
                        f"Login failed for {u.username} after user list fetch — "
                        f"password was likely zeroed in the database",
                    )

    async def test_password_not_zeroed_by_get_self(self):
        """Regression test: GET /user/ (get-self) must not zero the password.

        Same root cause as the user-list variant: the handler blanked
        ``user.password`` on a session-tracked object and later commits
        inside avatar resolution flushed the empty value to the DB.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user = gen_user()
            async with get_client(manager.app) as ac:
                await ac.post(
                    "/user/register",
                    json={
                        "username": user.username,
                        "password": user.password,
                        "verify_password": user.password,
                        "name": user.name,
                        "email": user.email,
                    },
                )
                login_resp = await ac.post(
                    "/user/login",
                    json={
                        "username": user.username,
                        "password": user.password,
                    },
                )
                self.assertEqual(login_resp.status_code, 200)
                token = login_resp.json()["token"]

                # Hit get-self — this used to zero the password
                self_resp = await ac.get(
                    "/user/",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(self_resp.status_code, 200)

                # User must still be able to log in
                login_after = await ac.post(
                    "/user/login",
                    json={
                        "username": user.username,
                        "password": user.password,
                    },
                )
                self.assertEqual(
                    login_after.status_code,
                    200,
                    "Login failed after GET /user/ — password was likely "
                    "zeroed in the database",
                )

    async def test_password_not_zeroed_by_profile_view(self):
        """Regression test: GET /user/profile/{id} must not zero the password."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user = gen_user()
            async with get_client(manager.app) as ac:
                reg = await ac.post(
                    "/user/register",
                    json={
                        "username": user.username,
                        "password": user.password,
                        "verify_password": user.password,
                        "name": user.name,
                        "email": user.email,
                    },
                )
                self.assertEqual(reg.status_code, 200)
                user_id = reg.json()["id"]

                login_resp = await ac.post(
                    "/user/login",
                    json={
                        "username": user.username,
                        "password": user.password,
                    },
                )
                self.assertEqual(login_resp.status_code, 200)
                token = login_resp.json()["token"]

                # View own profile — this used to zero the password
                profile_resp = await ac.get(
                    f"/user/profile/{user_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(profile_resp.status_code, 200)

                # User must still be able to log in
                login_after = await ac.post(
                    "/user/login",
                    json={
                        "username": user.username,
                        "password": user.password,
                    },
                )
                self.assertEqual(
                    login_after.status_code,
                    200,
                    "Login failed after profile view — password was likely "
                    "zeroed in the database",
                )

    async def test_password_not_zeroed_by_profile_update(self):
        """Regression test: PUT /user/update must not zero the password."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user = gen_user()
            async with get_client(manager.app) as ac:
                reg = await ac.post(
                    "/user/register",
                    json={
                        "username": user.username,
                        "password": user.password,
                        "verify_password": user.password,
                        "name": user.name,
                        "email": user.email,
                    },
                )
                self.assertEqual(reg.status_code, 200)
                user_id = reg.json()["id"]

                login_resp = await ac.post(
                    "/user/login",
                    json={
                        "username": user.username,
                        "password": user.password,
                    },
                )
                self.assertEqual(login_resp.status_code, 200)
                token = login_resp.json()["token"]

                # Update profile (name only) — this used to zero the password
                update_resp = await ac.put(
                    "/user/update",
                    json={"user_id": user_id, "name": "New Display Name"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(update_resp.status_code, 200)

                # User must still be able to log in
                login_after = await ac.post(
                    "/user/login",
                    json={
                        "username": user.username,
                        "password": user.password,
                    },
                )
                self.assertEqual(
                    login_after.status_code,
                    200,
                    "Login failed after profile update — password was likely "
                    "zeroed in the database",
                )


if __name__ == "__main__":
    unittest.main()
