"""
API-level tests for the /streams REST endpoints.

The stream core (txwtf.core.streams) used to be synchronous while every
/streams endpoint handed it the AsyncSession yielded by
txwtf.core.db.get_session, so the first query in any endpoint raised
"AttributeError: 'coroutine' object has no attribute 'first'" and every
request returned 500. tests/test_streams.py only covers the core with an
in-process session and tests/test_stream_messaging.py mocks the HTTP client,
so nothing exercised the real endpoints.

These tests drive the endpoints over HTTP with the same harness as
tests/test_security_content.py (reset_test_database, create_app,
LifespanManager, ASGITransport AsyncClient, register + login for a bearer)
and cover the full lifecycle: create, read, list, update and delete a stream,
plus the invitation / subscription / permission / publish flows between two
users. The application lifespan starts the in-memory event bus, so the
publish paths exercise real (awaited) event emission as well.
"""

from contextlib import asynccontextmanager
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core import gen_user
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class _StreamsApiBase(unittest.IsolatedAsyncioTestCase):
    """Shared harness mirroring tests/test_security_content.py."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        """Register a default-group user and return (user, token)."""
        fakeuser = gen_user()
        async with get_client(manager.app) as ac:
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            response = await ac.post("/user/register", json=data)
            self.assertEqual(response.status_code, 200, response.text)
            user = response.json()

            login_data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
            }
            response = await ac.post("/user/login", json=login_data)
            self.assertEqual(response.status_code, 200, response.text)
            token = response.json()["token"]
            return user, token

    @staticmethod
    def _auth(token):
        return {"Authorization": f"Bearer {token}"}

    async def _create_stream(self, ac, **payload):
        response = await ac.post("/streams/", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class TestStreamCrud(_StreamsApiBase):
    """Create, read, list, update and delete a stream over HTTP."""

    async def test_create_read_update_delete_stream(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                # Create
                created = await self._create_stream(
                    ac, name="Alice Chat", description="<p>hello</p>"
                )
                stream_id = created["id"]
                self.assertEqual(created["name"], "Alice Chat")
                self.assertEqual(created["slug"], "alice-chat")
                self.assertEqual(created["description"], "<p>hello</p>")
                self.assertEqual(created["owner_id"], user["id"])
                self.assertEqual(created["visibility"], "private")
                self.assertTrue(created["enabled"])
                self.assertTrue(created["is_owner"])
                self.assertTrue(created["is_subscribed"])
                self.assertEqual(created["subscriber_count"], 1)

                # Read
                response = await ac.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 200, response.text)
                fetched = response.json()
                self.assertEqual(fetched["id"], stream_id)
                self.assertEqual(fetched["slug"], "alice-chat")
                self.assertTrue(fetched["is_owner"])
                self.assertTrue(fetched["is_subscribed"])
                self.assertEqual(fetched["subscriber_count"], 1)

                # List (owned)
                response = await ac.get("/streams/", params={"owned_only": "true"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([s["id"] for s in response.json()], [stream_id])

                # Update
                response = await ac.put(
                    f"/streams/{stream_id}",
                    json={
                        "name": "Renamed",
                        "visibility": "public",
                        "max_subscribers": 10,
                        "description": "<p>x<script>alert(1)</script></p>",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                updated = response.json()
                self.assertEqual(updated["name"], "Renamed")
                self.assertEqual(updated["visibility"], "public")
                self.assertEqual(updated["max_subscribers"], 10)
                self.assertNotIn("<script", updated["description"])
                self.assertIn("x", updated["description"])

                # Read back reflects the update
                response = await ac.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["name"], "Renamed")
                self.assertEqual(response.json()["visibility"], "public")

                # Delete
                response = await ac.delete(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 200, response.text)

                response = await ac.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 404, response.text)

                response = await ac.get("/streams/", params={"owned_only": "true"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), [])

    async def test_duplicate_slug_is_a_client_error(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                await self._create_stream(ac, name="First", slug="taken")
                response = await ac.post(
                    "/streams/", json={"name": "Second", "slug": "taken"}
                )
                self.assertEqual(response.status_code, 400, response.text)

    async def test_invalid_visibility_is_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                response = await ac.post(
                    "/streams/", json={"name": "Bad", "visibility": "bogus"}
                )
                self.assertEqual(response.status_code, 400, response.text)

    async def test_non_owner_cannot_read_update_or_delete_private_stream(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token = await self._register_and_login(manager)
            _, bob_token = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                stream = await self._create_stream(ac, name="Alice Private")
            stream_id = stream["id"]

            # Anonymous read of a private stream is denied.
            async with get_client(manager.app) as anon:
                response = await anon.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 403, response.text)

            async with get_client(manager.app, self._auth(bob_token)) as bob:
                response = await bob.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 403, response.text)

                response = await bob.put(f"/streams/{stream_id}", json={"name": "x"})
                self.assertEqual(response.status_code, 403, response.text)

                response = await bob.delete(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 403, response.text)

                # The listing must not leak the private stream to Bob.
                response = await bob.get("/streams/")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn(stream_id, [s["id"] for s in response.json()])

            # Alice still sees it (proves the filter is not over-broad).
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                response = await ac.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 200, response.text)

    async def test_static_routes_are_not_shadowed_by_stream_id(self):
        """GET /streams/public and /streams/invitations are literal paths that
        must be routed ahead of GET /streams/{stream_id}; otherwise the int
        path parameter rejects them with 422."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                public = await self._create_stream(
                    ac, name="Town Square", visibility="public"
                )
                await self._create_stream(ac, name="Hidden")

                response = await ac.get("/streams/invitations")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), [])

            async with get_client(manager.app) as anon:
                response = await anon.get("/streams/public")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([s["id"] for s in response.json()], [public["id"]])
                self.assertFalse(response.json()[0]["is_owner"])
                self.assertFalse(response.json()[0]["is_subscribed"])


class TestStreamMembership(_StreamsApiBase):
    """Invitations, subscriptions, permissions and publishing over HTTP."""

    async def test_invite_accept_publish_and_remove(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token = await self._register_and_login(manager)
            bob, bob_token = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                stream = await self._create_stream(ac, name="Alice Room")
                stream_id = stream["id"]

                # Alice invites Bob with write access.
                response = await ac.post(
                    f"/streams/{stream_id}/invite",
                    json={
                        "user_id": bob["id"],
                        "grant_read": True,
                        "grant_write": True,
                        "message": "join me",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)

            async with get_client(manager.app, self._auth(bob_token)) as bc:
                # Not yet a subscriber: still denied.
                response = await bc.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 403, response.text)

                response = await bc.get("/streams/invitations")
                self.assertEqual(response.status_code, 200, response.text)
                invitations = response.json()
                self.assertEqual(len(invitations), 1)
                invitation = invitations[0]
                self.assertEqual(invitation["stream_id"], stream_id)
                self.assertEqual(invitation["stream_slug"], "alice-room")
                self.assertEqual(invitation["inviter_id"], alice["id"])
                self.assertEqual(invitation["invitee_id"], bob["id"])
                self.assertEqual(invitation["message"], "join me")
                self.assertEqual(invitation["status"], "pending")
                self.assertTrue(invitation["grant_write"])

                invitation_id = invitation["id"]
                response = await bc.post(f"/streams/invitations/{invitation_id}/accept")
                self.assertEqual(response.status_code, 200, response.text)

                response = await bc.get("/streams/invitations")
                self.assertEqual(response.json(), [])

                response = await bc.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["is_subscribed"])
                self.assertFalse(response.json()["is_owner"])
                self.assertEqual(response.json()["subscriber_count"], 2)

                response = await bc.get("/streams/", params={"subscribed_only": 1})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([s["id"] for s in response.json()], [stream_id])

                # Subscriber listing is owner/manager only.
                response = await bc.get(f"/streams/{stream_id}/subscribers")
                self.assertEqual(response.status_code, 403, response.text)

                response = await bc.post(
                    f"/streams/{stream_id}/publish",
                    json={"message": "hi alice", "message_type": "text"},
                )
                self.assertEqual(response.status_code, 200, response.text)

            bob_id = bob["id"]
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                response = await ac.get(f"/streams/{stream_id}/subscribers")
                self.assertEqual(response.status_code, 200, response.text)
                subs = {s["user_id"]: s for s in response.json()}
                self.assertEqual(set(subs), {alice["id"], bob_id})
                self.assertTrue(subs[bob_id]["can_write"])
                self.assertFalse(subs[bob_id]["can_manage"])
                self.assertEqual(subs[bob_id]["invited_by_id"], alice["id"])

                response = await ac.put(
                    f"/streams/{stream_id}/subscribers/{bob_id}/permissions",
                    json={"can_write": False},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertFalse(response.json()["can_write"])
                self.assertTrue(response.json()["can_read"])

            async with get_client(manager.app, self._auth(bob_token)) as bc:
                response = await bc.post(
                    f"/streams/{stream_id}/publish",
                    json={"message": "still here?"},
                )
                self.assertEqual(response.status_code, 403, response.text)

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                response = await ac.delete(f"/streams/{stream_id}/subscribers/{bob_id}")
                self.assertEqual(response.status_code, 200, response.text)

            async with get_client(manager.app, self._auth(bob_token)) as bc:
                response = await bc.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 403, response.text)

    async def test_decline_invitation(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token = await self._register_and_login(manager)
            bob, bob_token = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                stream = await self._create_stream(ac, name="Declined Room")
                stream_id = stream["id"]
                response = await ac.post(
                    f"/streams/{stream_id}/invite", json={"user_id": bob["id"]}
                )
                self.assertEqual(response.status_code, 200, response.text)

            async with get_client(manager.app, self._auth(bob_token)) as bc:
                response = await bc.get("/streams/invitations")
                invitation_id = response.json()[0]["id"]
                response = await bc.post(
                    f"/streams/invitations/{invitation_id}/decline"
                )
                self.assertEqual(response.status_code, 200, response.text)

                response = await bc.get("/streams/invitations")
                self.assertEqual(response.json(), [])
                response = await bc.get(f"/streams/{stream_id}")
                self.assertEqual(response.status_code, 403, response.text)

            # Someone else's invitation cannot be accepted.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                response = await ac.post(f"/streams/invitations/{invitation_id}/accept")
                self.assertEqual(response.status_code, 403, response.text)

    async def test_public_stream_self_subscribe_and_unsubscribe(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token = await self._register_and_login(manager)
            _, bob_token = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                public = await self._create_stream(
                    ac, name="Open Mic", visibility="public", max_subscribers=2
                )
                private = await self._create_stream(ac, name="Closed Door")
            public_id = public["id"]
            private_id = private["id"]

            async with get_client(manager.app, self._auth(bob_token)) as bc:
                response = await bc.post(f"/streams/{public_id}/subscribe")
                self.assertEqual(response.status_code, 200, response.text)

                response = await bc.post(f"/streams/{public_id}/subscribe")
                self.assertEqual(response.status_code, 400, response.text)

                response = await bc.post(f"/streams/{private_id}/subscribe")
                self.assertEqual(response.status_code, 403, response.text)

                response = await bc.post("/streams/999999/subscribe")
                self.assertEqual(response.status_code, 404, response.text)

                response = await bc.get(f"/streams/{public_id}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["is_subscribed"])
                self.assertEqual(response.json()["subscriber_count"], 2)

                # Subscribers without write cannot publish to the stream.
                response = await bc.post(
                    f"/streams/{public_id}/publish", json={"message": "hey"}
                )
                self.assertEqual(response.status_code, 403, response.text)

                response = await bc.delete(f"/streams/{public_id}/subscribe")
                self.assertEqual(response.status_code, 200, response.text)

                response = await bc.get(f"/streams/{public_id}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertFalse(response.json()["is_subscribed"])
                self.assertEqual(response.json()["subscriber_count"], 1)

            # The owner cannot unsubscribe from their own stream.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                response = await ac.delete(f"/streams/{public_id}/subscribe")
                self.assertEqual(response.status_code, 403, response.text)


class TestStreamSearch(_StreamsApiBase):
    """GET /streams/search: discoverable streams only, case-insensitive
    substring over name / slug / description, wildcards taken literally."""

    async def _seed(self, manager):
        alice, token = await self._register_and_login(manager)
        async with get_client(manager.app, self._auth(token)) as ac:
            town = await self._create_stream(
                ac,
                name="Town Square",
                visibility="public",
                description="<p>Weekly meetup</p>",
            )
            quiet = await self._create_stream(
                ac, name="Quiet Room", slug="corner-room", visibility="public"
            )
            board = await self._create_stream(
                ac,
                name="Open Board",
                visibility="anonymous",
                allow_anonymous_read=True,
            )
            secret = await self._create_stream(
                ac, name="Secret Town Plans", description="<p>town</p>"
            )
            disabled = await self._create_stream(
                ac, name="Old Town Hall", visibility="public"
            )
            response = await ac.put(
                f"/streams/{disabled['id']}", json={"enabled": False}
            )
            self.assertEqual(response.status_code, 200, response.text)
        return (
            alice,
            token,
            {
                "town": town,
                "quiet": quiet,
                "board": board,
                "secret": secret,
                "disabled": disabled,
            },
        )

    @staticmethod
    def _ids(response):
        return [s["id"] for s in response.json()]

    async def test_search_matches_name_slug_and_description(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, _, s = await self._seed(manager)
            async with get_client(manager.app) as anon:
                # Name, case-insensitively; the private and disabled matches
                # are excluded.
                response = await anon.get("/streams/search", params={"query": "TOWN"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self._ids(response), [s["town"]["id"]])

                # Slug only.
                response = await anon.get("/streams/search", params={"query": "corner"})
                self.assertEqual(self._ids(response), [s["quiet"]["id"]])

                # Description.
                response = await anon.get("/streams/search", params={"query": "meetup"})
                self.assertEqual(self._ids(response), [s["town"]["id"]])

                response = await anon.get("/streams/search", params={"query": "zzz"})
                self.assertEqual(response.json(), [])

                # No query: every discoverable stream, ordered by name.
                response = await anon.get("/streams/search")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(
                    [x["name"] for x in response.json()],
                    ["Open Board", "Quiet Room", "Town Square"],
                )
                self.assertFalse(response.json()[0]["is_owner"])
                self.assertFalse(response.json()[0]["is_subscribed"])

    async def test_search_visibility_filter(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, _, s = await self._seed(manager)
            async with get_client(manager.app) as anon:
                response = await anon.get(
                    "/streams/search", params={"visibility": "anonymous"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self._ids(response), [s["board"]["id"]])

                response = await anon.get(
                    "/streams/search", params={"visibility": "public", "query": "room"}
                )
                self.assertEqual(self._ids(response), [s["quiet"]["id"]])

                for bad in ("private", "group", "bogus"):
                    response = await anon.get(
                        "/streams/search", params={"visibility": bad}
                    )
                    self.assertEqual(response.status_code, 400, response.text)

    async def test_search_never_leaks_private_streams_even_to_owner(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, s = await self._seed(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                response = await ac.get("/streams/search", params={"query": "secret"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), [])

                # The owner still sees it in their own listing.
                response = await ac.get("/streams/", params={"owned_only": "true"})
                self.assertIn(s["secret"]["id"], self._ids(response))

                # Authenticated callers get viewer annotations on hits.
                response = await ac.get("/streams/search", params={"query": "town"})
                self.assertEqual(self._ids(response), [s["town"]["id"]])
                hit = response.json()[0]
                self.assertTrue(hit["is_owner"])
                self.assertTrue(hit["is_subscribed"])
                self.assertEqual(hit["subscriber_count"], 1)

    async def test_search_treats_like_wildcards_literally(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                pct = await self._create_stream(
                    ac, name="100% Real", slug="pct", visibility="public"
                )
                await self._create_stream(
                    ac, name="100 Real", slug="plain", visibility="public"
                )
                under = await self._create_stream(
                    ac, name="a_b", slug="under", visibility="public"
                )
                await self._create_stream(
                    ac, name="axb", slug="axb", visibility="public"
                )

                response = await ac.get("/streams/search", params={"query": "100%"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self._ids(response), [pct["id"]])

                response = await ac.get("/streams/search", params={"query": "a_b"})
                self.assertEqual(self._ids(response), [under["id"]])
