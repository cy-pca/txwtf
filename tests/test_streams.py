"""
Tests for user-created streams functionality.
"""

import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, AsyncMock, patch

from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from txwtf.core.model import (
    Stream,
    StreamSubscriber,
    StreamInvitation,
    StreamVisibility,
    StreamInvitationStatus,
    User,
    Group,
    GroupAssociation,
)
from txwtf.core.streams import (
    generate_slug,
    create_stream,
    get_stream,
    update_stream,
    delete_stream,
    list_streams,
    list_public_streams,
    search_public_streams,
    can_access_stream,
    can_write_to_stream,
    can_invite_to_stream,
    can_manage_stream,
    subscribe_to_stream,
    unsubscribe_from_stream,
    invite_to_stream,
    list_pending_invitations,
    accept_invitation,
    decline_invitation,
    remove_subscriber,
    update_subscriber_permissions,
    list_subscribers,
    publish_to_stream,
    get_subscriber,
    StreamError,
    StreamNotFoundError,
    StreamPermissionError,
    StreamSlugExistsError,
    StreamMaxSubscribersError,
    InvitationNotFoundError,
    InvitationExpiredError,
    AlreadySubscribedError,
)


@pytest.fixture
async def engine():
    """Create an in-memory SQLite database on the async engine the core uses."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session(engine):
    """Create a database session (expire_on_commit=False, like get_session)."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
async def test_users(session):
    """Create test users."""
    user1 = User(
        id=1,
        username="alice",
        email="alice@example.com",
        password="hashed_password",
        name="Alice",
    )
    user2 = User(
        id=2,
        username="bob",
        email="bob@example.com",
        password="hashed_password",
        name="Bob",
    )
    user3 = User(
        id=3,
        username="charlie",
        email="charlie@example.com",
        password="hashed_password",
        name="Charlie",
    )
    session.add(user1)
    session.add(user2)
    session.add(user3)
    await session.commit()
    return {"alice": user1, "bob": user2, "charlie": user3}


@pytest.fixture
async def test_group(session, test_users):
    """Create a test group."""
    group = Group(
        id=1,
        name="test_group",
        desc="A test group",
        creator_user_id=1,
    )
    session.add(group)

    # Add Alice to the group
    assoc = GroupAssociation(
        id=1,
        group_id=1,
        user_id=1,
        is_group_admin=True,
    )
    session.add(assoc)
    await session.commit()
    return group


class TestGenerateSlug:
    """Tests for generate_slug function."""

    def test_simple_name(self):
        assert generate_slug("My Stream") == "my-stream"

    def test_special_characters(self):
        assert generate_slug("Hello! World?") == "hello-world"

    def test_multiple_spaces(self):
        assert generate_slug("Too   Many   Spaces") == "too-many-spaces"

    def test_leading_trailing_spaces(self):
        assert generate_slug("  padded  ") == "padded"

    def test_underscores(self):
        # Underscores are stripped like other special chars, so they become nothing
        assert (
            generate_slug("use_underscores") == "use-underscores"
            or generate_slug("use_underscores") == "useunderscores"
        )

    def test_numbers(self):
        assert generate_slug("stream123") == "stream123"

    def test_truncation(self):
        long_name = "a" * 150
        assert len(generate_slug(long_name)) <= 100


class TestCreateStream:
    """Tests for stream creation."""

    async def test_create_basic_stream(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Test Stream",
        )

        assert stream.id is not None
        assert stream.name == "Test Stream"
        assert stream.slug == "test-stream"
        assert stream.owner_id == 1
        assert stream.visibility == StreamVisibility.PRIVATE
        assert stream.enabled is True

    async def test_create_stream_with_custom_slug(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Test Stream",
            slug="custom-slug",
        )

        assert stream.slug == "custom-slug"

    async def test_create_public_stream(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public Stream",
            visibility=StreamVisibility.PUBLIC,
        )

        assert stream.visibility == StreamVisibility.PUBLIC

    async def test_owner_is_auto_subscribed(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Test Stream",
        )

        sub = await get_subscriber(session, stream.id, 1)
        assert sub is not None
        assert sub.accepted is True
        assert sub.can_read is True
        assert sub.can_write is True
        assert sub.can_invite is True
        assert sub.can_manage is True

    async def test_duplicate_slug_raises_error(self, session, test_users):
        await create_stream(session=session, owner_id=1, name="First", slug="my-slug")

        with pytest.raises(StreamSlugExistsError):
            await create_stream(
                session=session, owner_id=2, name="Second", slug="my-slug"
            )

    async def test_create_with_group_owner(self, session, test_users, test_group):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Group Stream",
            owner_group_id=1,
            visibility=StreamVisibility.GROUP,
        )

        assert stream.owner_group_id == 1
        assert stream.visibility == StreamVisibility.GROUP

    async def test_create_sanitizes_description(self, session, test_users):
        """Descriptions are Quill HTML rendered with innerHTML: strip XSS."""
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Test",
            description='<p>hi <img src="x" onerror="alert(1)"><script>alert(1)</script> there</p>',
        )

        assert "<script" not in stream.description
        assert "onerror" not in stream.description
        assert "hi" in stream.description and "there" in stream.description

    async def test_create_without_description_keeps_none(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        assert stream.description is None


class TestGetStream:
    """Tests for stream retrieval."""

    async def test_get_by_id(self, session, test_users):
        created = await create_stream(session=session, owner_id=1, name="Test")

        stream = await get_stream(session, stream_id=created.id)
        assert stream is not None
        assert stream.id == created.id

    async def test_get_by_slug(self, session, test_users):
        created = await create_stream(
            session=session, owner_id=1, name="Test", slug="test-slug"
        )

        stream = await get_stream(session, slug="test-slug")
        assert stream is not None
        assert stream.slug == "test-slug"

    async def test_get_nonexistent(self, session, test_users):
        stream = await get_stream(session, stream_id=999)
        assert stream is None


class TestUpdateStream:
    """Tests for stream updates."""

    async def test_update_name(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Original")

        updated = await update_stream(
            session=session,
            stream_id=stream.id,
            user_id=1,
            name="Updated Name",
        )

        assert updated.name == "Updated Name"

    async def test_update_visibility(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        updated = await update_stream(
            session=session,
            stream_id=stream.id,
            user_id=1,
            visibility=StreamVisibility.PUBLIC,
        )

        assert updated.visibility == StreamVisibility.PUBLIC

    async def test_update_requires_manage_permission(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        with pytest.raises(StreamPermissionError):
            await update_stream(
                session=session,
                stream_id=stream.id,
                user_id=2,  # Not the owner
                name="Hacked",
            )

    async def test_update_nonexistent_raises_error(self, session, test_users):
        with pytest.raises(StreamNotFoundError):
            await update_stream(
                session=session,
                stream_id=999,
                user_id=1,
                name="Test",
            )

    async def test_update_sanitizes_description(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        updated = await update_stream(
            session=session,
            stream_id=stream.id,
            user_id=1,
            description='<p>hi <img src="x" onerror="alert(1)"><script>alert(1)</script> there</p>',
        )

        assert "<script" not in updated.description
        assert "onerror" not in updated.description
        assert "hi" in updated.description

    async def test_update_normalizes_quill_bullet_list(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        updated = await update_stream(
            session=session,
            stream_id=stream.id,
            user_id=1,
            description='<ol><li data-list="bullet">one</li><li data-list="bullet">two</li></ol>',
        )

        assert "<ul>" in updated.description
        assert "<ol>" not in updated.description
        assert "data-list" not in updated.description


class TestDeleteStream:
    """Tests for stream deletion."""

    async def test_owner_can_delete(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")
        stream_id = stream.id

        result = await delete_stream(session=session, stream_id=stream_id, user_id=1)

        assert result is True
        assert await get_stream(session, stream_id=stream_id) is None

    async def test_non_owner_cannot_delete(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        with pytest.raises(StreamPermissionError):
            await delete_stream(session=session, stream_id=stream.id, user_id=2)

    async def test_delete_removes_subscribers(self, session, test_users):
        stream = await create_stream(
            session=session, owner_id=1, name="Test", visibility=StreamVisibility.PUBLIC
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        await delete_stream(session=session, stream_id=stream.id, user_id=1)

        subs = await list_subscribers(session, stream.id)
        assert len(subs) == 0


class TestAccessControl:
    """Tests for stream access control."""

    async def test_owner_can_access(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")
        assert await can_access_stream(session, stream.id, 1) is True

    async def test_non_subscriber_cannot_access_private(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")
        assert await can_access_stream(session, stream.id, 2) is False

    async def test_anyone_can_access_public(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        assert await can_access_stream(session, stream.id, 2) is True

    async def test_anonymous_cannot_access_without_flag(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Anonymous",
            visibility=StreamVisibility.ANONYMOUS,
        )
        assert await can_access_stream(session, stream.id, None) is False

    async def test_anonymous_can_access_with_flag(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Anonymous",
            visibility=StreamVisibility.ANONYMOUS,
            allow_anonymous_read=True,
        )
        assert await can_access_stream(session, stream.id, None) is True

    async def test_group_member_can_access_group_stream(
        self, session, test_users, test_group
    ):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Group Stream",
            owner_group_id=1,
            visibility=StreamVisibility.GROUP,
        )
        # Alice is in the group
        assert await can_access_stream(session, stream.id, 1) is True

    async def test_non_group_member_cannot_access_group_stream(
        self, session, test_users, test_group
    ):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Group Stream",
            owner_group_id=1,
            visibility=StreamVisibility.GROUP,
        )
        # Bob is not in the group
        assert await can_access_stream(session, stream.id, 2) is False


class TestSubscriptions:
    """Tests for stream subscriptions."""

    async def test_subscribe_to_public_stream(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )

        sub = await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        assert sub.user_id == 2
        assert sub.accepted is True
        assert sub.can_read is True
        assert sub.can_write is False  # Default for self-subscribe

    async def test_cannot_subscribe_to_private_stream(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")

        with pytest.raises(StreamPermissionError):
            await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

    async def test_cannot_double_subscribe(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        with pytest.raises(AlreadySubscribedError):
            await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

    async def test_unsubscribe(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        result = await unsubscribe_from_stream(
            session=session, stream_id=stream.id, user_id=2
        )

        assert result is True
        assert await get_subscriber(session, stream.id, 2) is None

    async def test_owner_cannot_unsubscribe(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        with pytest.raises(StreamPermissionError):
            await unsubscribe_from_stream(
                session=session, stream_id=stream.id, user_id=1
            )

    async def test_max_subscribers_enforced(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Limited",
            visibility=StreamVisibility.PUBLIC,
            max_subscribers=2,  # Owner counts as 1
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        with pytest.raises(StreamMaxSubscribersError):
            await subscribe_to_stream(session=session, stream_id=stream.id, user_id=3)


class TestInvitations:
    """Tests for stream invitations."""

    async def test_invite_user(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")

        invitation = await invite_to_stream(
            session=session,
            stream_id=stream.id,
            inviter_id=1,
            invitee_id=2,
            grant_read=True,
            grant_write=True,
        )

        assert invitation.invitee_id == 2
        assert invitation.grant_write is True
        assert invitation.status == StreamInvitationStatus.PENDING

    async def test_non_inviter_cannot_invite(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")

        with pytest.raises(StreamPermissionError):
            await invite_to_stream(
                session=session,
                stream_id=stream.id,
                inviter_id=2,  # Not the owner and no invite permission
                invitee_id=3,
            )

    async def test_accept_invitation(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")
        invitation = await invite_to_stream(
            session=session,
            stream_id=stream.id,
            inviter_id=1,
            invitee_id=2,
        )

        sub = await accept_invitation(
            session=session,
            invitation_id=invitation.id,
            user_id=2,
        )

        assert sub.user_id == 2
        assert sub.accepted is True

        # Check invitation status
        refreshed_inv = await session.get(StreamInvitation, invitation.id)
        assert refreshed_inv.status == StreamInvitationStatus.ACCEPTED

    async def test_decline_invitation(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")
        invitation = await invite_to_stream(
            session=session,
            stream_id=stream.id,
            inviter_id=1,
            invitee_id=2,
        )

        result = await decline_invitation(
            session=session,
            invitation_id=invitation.id,
            user_id=2,
        )

        assert result is True

        refreshed_inv = await session.get(StreamInvitation, invitation.id)
        assert refreshed_inv.status == StreamInvitationStatus.DECLINED

    async def test_cannot_accept_others_invitation(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")
        invitation = await invite_to_stream(
            session=session,
            stream_id=stream.id,
            inviter_id=1,
            invitee_id=2,
        )

        with pytest.raises(StreamPermissionError):
            await accept_invitation(
                session=session,
                invitation_id=invitation.id,
                user_id=3,  # Not the invitee
            )

    async def test_list_pending_invitations(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Private")
        await invite_to_stream(
            session=session, stream_id=stream.id, inviter_id=1, invitee_id=2
        )

        invitations = await list_pending_invitations(session, user_id=2)

        assert len(invitations) == 1
        assert invitations[0].invitee_id == 2


class TestSubscriberManagement:
    """Tests for subscriber management."""

    async def test_remove_subscriber(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        result = await remove_subscriber(
            session=session,
            stream_id=stream.id,
            target_user_id=2,
            remover_user_id=1,
        )

        assert result is True
        assert await get_subscriber(session, stream.id, 2) is None

    async def test_cannot_remove_owner(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        with pytest.raises(StreamPermissionError):
            await remove_subscriber(
                session=session,
                stream_id=stream.id,
                target_user_id=1,  # Owner
                remover_user_id=1,
            )

    async def test_update_permissions(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        sub = await update_subscriber_permissions(
            session=session,
            stream_id=stream.id,
            target_user_id=2,
            updater_user_id=1,
            can_write=True,
        )

        assert sub.can_write is True

    async def test_list_subscribers(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        subs = await list_subscribers(session, stream.id)

        assert len(subs) == 2  # Owner + Bob
        user_ids = [s.user_id for s in subs]
        assert 1 in user_ids
        assert 2 in user_ids


class TestPublishToStream:
    """Tests for publishing to streams."""

    async def test_owner_can_publish(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")
        event_bus = MagicMock()
        event_bus.publish = AsyncMock()

        result = await publish_to_stream(
            session=session,
            stream_id=stream.id,
            user_id=1,
            message="Hello world",
            event_bus=event_bus,
        )

        assert result is True
        event_bus.publish.assert_called_once()

    async def test_subscriber_with_write_can_publish(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)
        await update_subscriber_permissions(
            session=session,
            stream_id=stream.id,
            target_user_id=2,
            updater_user_id=1,
            can_write=True,
        )

        event_bus = MagicMock()
        event_bus.publish = AsyncMock()

        result = await publish_to_stream(
            session=session,
            stream_id=stream.id,
            user_id=2,
            message="Hello",
            event_bus=event_bus,
        )

        assert result is True

    async def test_subscriber_without_write_cannot_publish(self, session, test_users):
        stream = await create_stream(
            session=session,
            owner_id=1,
            name="Public",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=stream.id, user_id=2)

        event_bus = MagicMock()

        with pytest.raises(StreamPermissionError):
            await publish_to_stream(
                session=session,
                stream_id=stream.id,
                user_id=2,
                message="Hello",
                event_bus=event_bus,
            )

    async def test_publish_without_event_bus_returns_false(self, session, test_users):
        stream = await create_stream(session=session, owner_id=1, name="Test")

        result = await publish_to_stream(
            session=session,
            stream_id=stream.id,
            user_id=1,
            message="Hello",
            event_bus=None,
        )

        assert result is False


class TestListStreams:
    """Tests for stream listing."""

    async def test_list_owned_streams(self, session, test_users):
        await create_stream(session=session, owner_id=1, name="Stream 1")
        await create_stream(session=session, owner_id=1, name="Stream 2")
        await create_stream(session=session, owner_id=2, name="Stream 3")

        streams = await list_streams(session, user_id=1, owned_only=True)

        assert len(streams) == 2
        for s in streams:
            assert s.owner_id == 1

    async def test_list_subscribed_streams(self, session, test_users):
        s1 = await create_stream(
            session=session,
            owner_id=1,
            name="Stream 1",
            visibility=StreamVisibility.PUBLIC,
        )
        s2 = await create_stream(
            session=session,
            owner_id=1,
            name="Stream 2",
            visibility=StreamVisibility.PUBLIC,
        )
        await subscribe_to_stream(session=session, stream_id=s1.id, user_id=2)

        streams = await list_streams(session, user_id=2, subscribed_only=True)

        assert len(streams) == 1
        assert streams[0].id == s1.id

    async def test_list_public_streams(self, session, test_users):
        await create_stream(
            session=session,
            owner_id=1,
            name="Private",
            visibility=StreamVisibility.PRIVATE,
        )
        await create_stream(
            session=session,
            owner_id=1,
            name="Public 1",
            visibility=StreamVisibility.PUBLIC,
        )
        await create_stream(
            session=session,
            owner_id=1,
            name="Public 2",
            visibility=StreamVisibility.ANONYMOUS,
        )

        streams = await list_public_streams(session)

        assert len(streams) == 2

    async def test_search_public_streams(self, session, test_users):
        public = await create_stream(
            session=session,
            owner_id=1,
            name="Town Square",
            slug="town-square",
            description="<p>weekly meetup</p>",
            visibility=StreamVisibility.PUBLIC,
        )
        anon = await create_stream(
            session=session,
            owner_id=1,
            name="Open Board",
            slug="board",
            visibility=StreamVisibility.ANONYMOUS,
        )
        await create_stream(
            session=session,
            owner_id=1,
            name="Secret Town",
            slug="secret-town",
            visibility=StreamVisibility.PRIVATE,
        )

        # Name (case-insensitive), slug and description all match; the
        # private stream never does.
        assert [s.id for s in await search_public_streams(session, "TOWN")] == [
            public.id
        ]
        assert [s.id for s in await search_public_streams(session, "board")] == [
            anon.id
        ]
        assert [s.id for s in await search_public_streams(session, "meetup")] == [
            public.id
        ]
        assert await search_public_streams(session, "secret") == []

        # No term lists every discoverable stream ordered by name; a
        # discoverable visibility narrows it.
        assert [s.name for s in await search_public_streams(session)] == [
            "Open Board",
            "Town Square",
        ]
        assert [
            s.id
            for s in await search_public_streams(
                session, visibility=StreamVisibility.ANONYMOUS
            )
        ] == [anon.id]

        # LIKE metacharacters are literal.
        assert await search_public_streams(session, "%") == []

        # Non-discoverable visibilities are refused rather than leaking.
        with pytest.raises(ValueError):
            await search_public_streams(session, visibility=StreamVisibility.PRIVATE)
