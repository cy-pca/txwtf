"""
Rotating a client secret revokes the client's tokens.

A rotation is what an operator does after a secret leaks, so the operative
question is whether the leaked credential stops being useful. Replacing the
stored hash alone does not achieve that: it blocks the client-authenticated
calls (refresh, revocation, introspection) but leaves access tokens already in
circulation working at /oauth/userinfo until they expire -- up to an hour in
which whoever holds the leaked secret still has whatever they obtained with
it.

The docs and the `_revoke_all_grants_for_client` docstring both claimed
rotation revoked; the code did not. These tests pin the behaviour so the claim
and the code cannot drift apart again.
"""

import os
import unittest

from sqlmodel import select

from tests.utils import ensure_users, reset_test_database
from txwtf.core import oidc_flow
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import OIDCRefreshToken, OIDCToken


class TestSecretRotationRevokes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._engine = get_engine(
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://",
            use_null_pool=True,
        )
        self.addAsyncCleanup(self._engine.dispose)
        # The users the tests issue tokens for: 1-3 get access tokens, 7 a
        # refresh token. oidc_token.user_id and oidc_refresh_token.user_id
        # are foreign keys that PostgreSQL and MySQL enforce.
        await ensure_users(self._engine, 1, 2, 3, 7)

    async def _client(self, name="rp", confidential=True):
        async with get_session(self._engine) as session:
            client_id, secret = await oidc_flow.register_oidc_client(
                session,
                name,
                ["https://rp.example/cb"],
                is_confidential=confidential,
            )
        return client_id, secret

    async def _live_counts(self, client_id):
        async with get_session(self._engine) as session:
            access = (
                await session.exec(
                    select(OIDCToken).where(
                        OIDCToken.client_id == client_id,
                        OIDCToken.revoked == False,  # noqa: E712
                    )
                )
            ).all()
            refresh = (
                await session.exec(
                    select(OIDCRefreshToken).where(
                        OIDCRefreshToken.client_id == client_id,
                        OIDCRefreshToken.revoked == False,  # noqa: E712
                    )
                )
            ).all()
        return len(access), len(refresh)

    async def test_rotation_returns_the_secret_and_a_revoked_count(self):
        client_id, first = await self._client()
        async with get_session(self._engine) as session:
            result = await oidc_flow.rotate_client_secret(session, client_id)

        self.assertIsNotNone(result)
        secret, revoked = result
        self.assertTrue(secret)
        self.assertNotEqual(secret, first, "rotation returned the old secret")
        self.assertEqual(revoked, 0, "nothing was outstanding to revoke")

    async def test_rotation_revokes_access_tokens_for_every_user(self):
        """The leaked secret must stop being useful, not just stop authenticating.

        Access tokens are what an attacker actually holds; leaving them alive
        is what would make the rotation cosmetic.
        """
        client_id, _ = await self._client()
        async with get_session(self._engine) as session:
            for user_id in (1, 2, 3):
                await oidc_flow.issue_access_token(
                    session, client_id, user_id, "openid"
                )

        access, _ = await self._live_counts(client_id)
        self.assertEqual(access, 3, "precondition: three live tokens")

        async with get_session(self._engine) as session:
            _secret, revoked = await oidc_flow.rotate_client_secret(session, client_id)

        self.assertGreaterEqual(revoked, 3)
        access, _ = await self._live_counts(client_id)
        self.assertEqual(access, 0, "access tokens survived the rotation")

    async def test_rotation_revokes_refresh_tokens_too(self):
        # A surviving refresh token would let the holder mint fresh access
        # tokens -- except it also needs the secret, which is why this is
        # belt-and-braces rather than the main point. It still should not
        # survive an operation whose purpose is to invalidate the grant.
        from datetime import datetime, timezone

        client_id, _ = await self._client()
        async with get_session(self._engine) as session:
            await oidc_flow.issue_refresh_token(
                session, client_id, 7, "openid", datetime.now(timezone.utc)
            )

        _access, refresh = await self._live_counts(client_id)
        self.assertEqual(refresh, 1, "precondition: one live refresh token")

        async with get_session(self._engine) as session:
            await oidc_flow.rotate_client_secret(session, client_id)

        _access, refresh = await self._live_counts(client_id)
        self.assertEqual(refresh, 0, "refresh token survived the rotation")

    async def test_rotation_does_not_touch_another_client(self):
        """Blast radius is this registration, not the whole provider."""
        victim, _ = await self._client("victim")
        bystander, _ = await self._client("bystander")
        async with get_session(self._engine) as session:
            await oidc_flow.issue_access_token(session, victim, 1, "openid")
            await oidc_flow.issue_access_token(session, bystander, 1, "openid")

        async with get_session(self._engine) as session:
            await oidc_flow.rotate_client_secret(session, victim)

        self.assertEqual((await self._live_counts(victim))[0], 0)
        self.assertEqual(
            (await self._live_counts(bystander))[0],
            1,
            "rotating one client revoked another client's tokens",
        )

    async def test_the_new_secret_verifies_and_the_old_one_does_not(self):
        client_id, old = await self._client()
        async with get_session(self._engine) as session:
            new, _ = await oidc_flow.rotate_client_secret(session, client_id)

        async with get_session(self._engine) as session:
            client = await oidc_flow.get_oidc_client(session, client_id)
            from werkzeug.security import check_password_hash

            self.assertTrue(check_password_hash(client.client_secret_hash, new))
            self.assertFalse(check_password_hash(client.client_secret_hash, old))

    async def test_a_public_client_cannot_be_rotated(self):
        # It has no secret by design; minting one would hand it a credential
        # the token endpoint will never accept.
        client_id, secret = await self._client("spa", confidential=False)
        self.assertIsNone(secret)
        async with get_session(self._engine) as session:
            self.assertIsNone(await oidc_flow.rotate_client_secret(session, client_id))

    async def test_an_unknown_client_is_none_not_an_error(self):
        async with get_session(self._engine) as session:
            self.assertIsNone(
                await oidc_flow.rotate_client_secret(session, "no-such-client")
            )

    async def test_rotation_is_audited_with_the_revoked_count(self):
        from txwtf.core.codes import SystemLogEventCode
        from txwtf.core.model import SystemLog

        client_id, _ = await self._client()
        async with get_session(self._engine) as session:
            await oidc_flow.issue_access_token(session, client_id, 1, "openid")
        async with get_session(self._engine) as session:
            await oidc_flow.rotate_client_secret(session, client_id)

        async with get_session(self._engine) as session:
            rows = (
                await session.exec(
                    select(SystemLog).where(
                        SystemLog.event_code
                        == int(SystemLogEventCode.OIDCClientSecretRotated)
                    )
                )
            ).all()
        self.assertTrue(rows, "rotation was not audited")
        self.assertIn("revoked", rows[-1].event_desc)


if __name__ == "__main__":
    unittest.main()
