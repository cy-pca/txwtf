"""
Tests for DM group chat management (POST_TYPES feature 14).

Group conversations have roles (owner / admin / member) and management
operations layered on top of the basic group DM:

- Owners and admins can add participants and rename the group.
- Owners and admins can remove members; only the owner can remove an admin,
  and nobody can remove the owner.
- Only the owner can promote/demote between admin and member.
- Any member can leave; the owner can only leave after transferring ownership
  (or as the last participant, which deletes the group).
- Only the owner can delete the group (hard-deletes all messages).
- Management operations emit centered "system" messages (sender_id == 0) into
  the thread.

Covers, via the HTTP API:
- Listing participants with roles.
- Adding participants (owner) + a system message is recorded.
- Enforcing ``max_participants`` ("group full").
- Removing a participant; cannot remove the owner; an admin cannot remove
  another admin (owner can).
- Promote/demote roles (owner only); a non-owner is rejected.
- Renaming the group (owner/admin); empty name rejected.
- Leaving a group; the owner cannot leave while others remain.
- Deleting a group (owner only); a non-owner is rejected.
- Non-participants are rejected from management/read endpoints.
"""

from contextlib import asynccontextmanager
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import gen_user
from txwtf.core.model import (
    Conversation,
    ConversationParticipant,
    DirectMessage,
    NotificationType,
    User,
)
from txwtf.core.notification import create_notification
from txwtf.core.social import get_dm_gone_stats, resolve_gone_notifications
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestDMGroupManagement(unittest.IsolatedAsyncioTestCase):
    """Integration tests for group chat management."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_user(self, manager):
        """Register + log in a user. Returns (headers, user_id, username)."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_client(manager.app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": email,
                    "add_user_to_default_group": True,
                },
            )
            assert reg.status_code == 200, reg.text
            login = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert login.status_code == 200, login.text
            token = login.json()["token"]

        async with get_session(self._app._engine) as session:
            res = await session.exec(select(User).where(User.username == username))
            uid = res.first().id

        return {"Authorization": f"Bearer {token}"}, uid, username

    async def _create_group(self, manager, headers, participant_ids, name="Crew"):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/dm/conversations/group",
                json={"participant_ids": participant_ids, "name": name},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["id"]

    async def _participants(self, manager, headers, conv_id):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.get(f"/social/dm/conversations/{conv_id}/participants")
            return resp.status_code, resp.json() if resp.status_code == 200 else None

    async def _role_of(self, participants, user_id):
        for p in participants:
            if p["user_id"] == user_id:
                return p["role"]
        return None

    async def _setup_group(self, manager):
        """Throwaway admin (id==1), then owner + two members + a group.

        Returns (owner_h, owner_id, m1_h, m1_id, m2_h, m2_id, conv_id).
        """
        await self._register_user(manager)
        owner_h, owner_id, _ = await self._register_user(manager)
        m1_h, m1_id, _ = await self._register_user(manager)
        m2_h, m2_id, _ = await self._register_user(manager)
        conv_id = await self._create_group(manager, owner_h, [m1_id, m2_id])
        return owner_h, owner_id, m1_h, m1_id, m2_h, m2_id, conv_id

    # ------------------------------------------------------------------ tests

    async def test_list_participants_with_roles(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, _, m1_id, _, m2_id, conv_id = await self._setup_group(
                manager
            )
            status, parts = await self._participants(manager, owner_h, conv_id)
            self.assertEqual(status, 200)
            self.assertEqual(len(parts), 3)
            self.assertEqual(await self._role_of(parts, owner_id), "owner")
            self.assertEqual(await self._role_of(parts, m1_id), "member")
            self.assertEqual(await self._role_of(parts, m2_id), "member")

    async def test_add_participant_and_system_message(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, _, _, _, _, conv_id = await self._setup_group(manager)
            new_h, new_id, _ = await self._register_user(manager)

            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}/participants",
                    json={"user_ids": [new_id]},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertIn(new_id, resp.json()["added"])

            status, parts = await self._participants(manager, owner_h, conv_id)
            self.assertEqual(len(parts), 4)
            self.assertEqual(await self._role_of(parts, new_id), "member")

            # A system message (sender_id == 0) was recorded for the add.
            async with get_session(self._app._engine) as session:
                rows = (
                    await session.exec(
                        select(DirectMessage).where(
                            DirectMessage.conversation_id == conv_id,
                            DirectMessage.sender_id == 0,
                        )
                    )
                ).all()
                self.assertTrue(len(rows) >= 1)

    async def test_message_list_marks_system_messages(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, _, _, _, _, _, conv_id = await self._setup_group(manager)
            new_h, new_id, _ = await self._register_user(manager)
            async with get_client(manager.app, owner_h) as ac:
                await ac.post(
                    f"/social/dm/conversations/{conv_id}/participants",
                    json={"user_ids": [new_id]},
                )
                resp = await ac.get(f"/social/dm/conversations/{conv_id}/messages")
                self.assertEqual(resp.status_code, 200, resp.text)
                msgs = resp.json()
                sys_msgs = [m for m in msgs if m.get("is_system")]
                self.assertTrue(len(sys_msgs) >= 1)
                self.assertEqual(sys_msgs[0]["sender_id"], 0)

    async def test_group_full_enforced(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, _, _, _, _, conv_id = await self._setup_group(manager)
            new_h, new_id, _ = await self._register_user(manager)

            # Shrink the cap so the group is already full (3 active members).
            async with get_session(self._app._engine) as session:
                conv = (
                    await session.exec(
                        select(Conversation).where(Conversation.id == conv_id)
                    )
                ).first()
                conv.max_participants = 3
                session.add(conv)
                await session.commit()

            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}/participants",
                    json={"user_ids": [new_id]},
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_remove_participant(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, _, m1_id, _, _, conv_id = await self._setup_group(
                manager
            )
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.delete(
                    f"/social/dm/conversations/{conv_id}/participants/{m1_id}"
                )
                self.assertEqual(resp.status_code, 200, resp.text)

            status, parts = await self._participants(manager, owner_h, conv_id)
            self.assertEqual(len(parts), 2)
            self.assertIsNone(await self._role_of(parts, m1_id))

    async def test_cannot_remove_owner(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, _, _, conv_id = await self._setup_group(
                manager
            )
            # Promote m1 to admin so they have manage permission, then have
            # them try to remove the owner -> rejected.
            async with get_client(manager.app, owner_h) as ac:
                await ac.put(
                    f"/social/dm/conversations/{conv_id}/participants/{m1_id}/role",
                    json={"role": "admin"},
                )
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.delete(
                    f"/social/dm/conversations/{conv_id}/participants/{owner_id}"
                )
                self.assertIn(resp.status_code, (401, 403))

    async def test_admin_cannot_remove_admin(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, m2_h, m2_id, conv_id = (
                await self._setup_group(manager)
            )
            # Promote both members to admin.
            async with get_client(manager.app, owner_h) as ac:
                await ac.put(
                    f"/social/dm/conversations/{conv_id}/participants/{m1_id}/role",
                    json={"role": "admin"},
                )
                await ac.put(
                    f"/social/dm/conversations/{conv_id}/participants/{m2_id}/role",
                    json={"role": "admin"},
                )
            # m1 (admin) tries to remove m2 (admin) -> rejected.
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.delete(
                    f"/social/dm/conversations/{conv_id}/participants/{m2_id}"
                )
                self.assertIn(resp.status_code, (401, 403))
            # Owner can remove an admin.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.delete(
                    f"/social/dm/conversations/{conv_id}/participants/{m2_id}"
                )
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_change_role_owner_only(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, m2_h, m2_id, conv_id = (
                await self._setup_group(manager)
            )
            # Owner promotes m1 to admin.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}/participants/{m1_id}/role",
                    json={"role": "admin"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["role"], "admin")

            # An admin (m1) cannot change roles -> rejected (owner only).
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}/participants/{m2_id}/role",
                    json={"role": "admin"},
                )
                self.assertIn(resp.status_code, (401, 403))

            # Owner demotes m1 back to member.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}/participants/{m1_id}/role",
                    json={"role": "member"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["role"], "member")

    async def test_transfer_ownership(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, _, m2_id, conv_id = await self._setup_group(
                manager
            )
            # Owner transfers ownership to m1.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}"
                    f"/participants/{m1_id}/transfer-ownership"
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["role"], "owner")

            # m1 is now owner; former owner is demoted to admin.
            status, parts = await self._participants(manager, m1_h, conv_id)
            self.assertEqual(await self._role_of(parts, m1_id), "owner")
            self.assertEqual(await self._role_of(parts, owner_id), "admin")

            # The former owner can no longer transfer ownership (not owner now).
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}"
                    f"/participants/{m2_id}/transfer-ownership"
                )
                self.assertIn(resp.status_code, (401, 403))

            # The new owner (m1) can transfer it onward to m2.
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}"
                    f"/participants/{m2_id}/transfer-ownership"
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["role"], "owner")

            # A system message was recorded for the transfer.
            async with get_session(self._app._engine) as session:
                rows = (
                    await session.exec(
                        select(DirectMessage).where(
                            DirectMessage.conversation_id == conv_id,
                            DirectMessage.sender_id == 0,
                        )
                    )
                ).all()
                self.assertTrue(
                    any("transferred ownership" in (r.content or "") for r in rows)
                )

    async def test_rename_group_owner_admin(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, m2_h, m2_id, conv_id = (
                await self._setup_group(manager)
            )
            # Owner renames.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}",
                    json={"name": "The A Team"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["name"], "The A Team")

            # A plain member cannot rename.
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}",
                    json={"name": "Hijacked"},
                )
                self.assertIn(resp.status_code, (401, 403))

            # Empty name is rejected (422 from Field validation).
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}",
                    json={"name": ""},
                )
                self.assertEqual(resp.status_code, 422, resp.text)

    async def test_member_can_leave(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, _, _, conv_id = await self._setup_group(
                manager
            )
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.post(f"/social/dm/conversations/{conv_id}/leave")
                self.assertEqual(resp.status_code, 200, resp.text)

            status, parts = await self._participants(manager, owner_h, conv_id)
            self.assertEqual(len(parts), 2)
            self.assertIsNone(await self._role_of(parts, m1_id))

    async def test_owner_cannot_leave_with_others(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, _, _, _, _, conv_id = await self._setup_group(manager)
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.post(f"/social/dm/conversations/{conv_id}/leave")
                self.assertIn(resp.status_code, (400, 403))

    async def test_delete_group_owner_only(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, _, _, conv_id = await self._setup_group(
                manager
            )
            # A member cannot delete.
            async with get_client(manager.app, m1_h) as ac:
                resp = await ac.delete(f"/social/dm/conversations/{conv_id}")
                self.assertIn(resp.status_code, (401, 403))

            # The owner can; messages/participants are hard-deleted.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.delete(f"/social/dm/conversations/{conv_id}")
                self.assertEqual(resp.status_code, 200, resp.text)

            async with get_session(self._app._engine) as session:
                conv = (
                    await session.exec(
                        select(Conversation).where(Conversation.id == conv_id)
                    )
                ).first()
                self.assertIsNone(conv)
                parts = (
                    await session.exec(
                        select(ConversationParticipant).where(
                            ConversationParticipant.conversation_id == conv_id
                        )
                    )
                ).all()
                self.assertEqual(len(parts), 0)

    async def test_delete_group_records_dm_tombstones(self):
        """Deleting a group hard-deletes its messages but records anonymized
        tombstones so analytics retain message metadata (POST_TYPES new gap)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, _, _, conv_id = await self._setup_group(
                manager
            )

            # Owner and a member each post a real message into the group.
            async with get_client(manager.app, owner_h) as ac:
                r1 = await ac.post(
                    f"/social/dm/conversations/{conv_id}/messages",
                    json={"content": "hello group"},
                )
                self.assertEqual(r1.status_code, 200, r1.text)
            async with get_client(manager.app, m1_h) as ac:
                r2 = await ac.post(
                    f"/social/dm/conversations/{conv_id}/messages",
                    json={"content": "hi back"},
                )
                self.assertEqual(r2.status_code, 200, r2.text)

            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.delete(f"/social/dm/conversations/{conv_id}")
                self.assertEqual(resp.status_code, 200, resp.text)

            # Messages are gone but tombstones recorded the deletion.
            async with get_session(self._app._engine) as session:
                gone = (
                    await session.exec(
                        select(DirectMessage).where(
                            DirectMessage.conversation_id == conv_id
                        )
                    )
                ).all()
                self.assertEqual(len(gone), 0)

                stats = await get_dm_gone_stats(session)
                # Both user messages were tombstoned as group deletions. System
                # messages (sender_id == 0) from group setup are tombstoned too,
                # so assert at least the two real messages are present.
                self.assertGreaterEqual(stats["deleted"], 2)
                self.assertEqual(stats["expired"], 0)
                self.assertEqual(stats["total"], stats["deleted"])

    async def test_delete_group_marks_conversation_notifications_stale(self):
        """Deleting a group flags notifications pointing at that conversation as
        stale (gone_reason ``conversation_deleted``) via the tombstone written
        at deletion, so they don't dead-link (POST_TYPES feature 5)."""
        from txwtf.core.model import Notification

        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, m1_h, m1_id, _, _, conv_id = await self._setup_group(
                manager
            )

            # Owner posts a message so the group has content to delete.
            async with get_client(manager.app, owner_h) as ac:
                r1 = await ac.post(
                    f"/social/dm/conversations/{conv_id}/messages",
                    json={"content": "hello group"},
                )
                self.assertEqual(r1.status_code, 200, r1.text)

            # Seed a conversation notification for the member.
            async with get_session(self._app._engine) as session:
                note = await create_notification(
                    session,
                    user_id=m1_id,
                    notification_type=NotificationType.DIRECT_MESSAGE,
                    message="New message in group",
                    related_id=conv_id,
                    related_type="conversation",
                )
                await session.commit()
                note_id = note.id

            # While the group is alive, the notification is not stale.
            async with get_session(self._app._engine) as session:
                seeded = (
                    await session.exec(
                        select(Notification).where(Notification.id == note_id)
                    )
                ).first()
                gone_map = await resolve_gone_notifications(session, [seeded])
                self.assertNotIn(note_id, gone_map)

            # Delete the group → writes SocialDMDeleted tombstones.
            async with get_client(manager.app, owner_h) as ac:
                resp = await ac.delete(f"/social/dm/conversations/{conv_id}")
                self.assertEqual(resp.status_code, 200, resp.text)

            # The seeded conversation notification now resolves as stale.
            async with get_session(self._app._engine) as session:
                seeded = (
                    await session.exec(
                        select(Notification).where(Notification.id == note_id)
                    )
                ).first()
                self.assertIsNotNone(seeded)
                gone_map = await resolve_gone_notifications(session, [seeded])
                self.assertIn(note_id, gone_map)
                self.assertEqual(gone_map[note_id], "conversation_deleted")

    async def test_non_participant_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_h, owner_id, _, _, _, _, conv_id = await self._setup_group(manager)
            outsider_h, outsider_id, _ = await self._register_user(manager)

            # Listing participants as an outsider -> rejected.
            async with get_client(manager.app, outsider_h) as ac:
                resp = await ac.get(f"/social/dm/conversations/{conv_id}/participants")
                self.assertIn(resp.status_code, (401, 403))

            # Adding participants as an outsider -> rejected.
            another_h, another_id, _ = await self._register_user(manager)
            async with get_client(manager.app, outsider_h) as ac:
                resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}/participants",
                    json={"user_ids": [another_id]},
                )
                self.assertIn(resp.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
