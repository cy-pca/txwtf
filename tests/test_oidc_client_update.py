"""
Editing a relying party's metadata in place (PATCH /admin/oidc/clients/{id}).

Before this existed the only way to correct a typo in a redirect URI was to
delete the client and register a new one -- which revokes every token,
withdraws every consent, and hands the relying party a new client_id. Fixing a
typo should not be indistinguishable from responding to a compromise.

So the properties worth pinning are the boundaries: what an edit may change,
what it must refuse, and that it does NOT revoke.
"""

import os
import unittest

from sqlmodel import select

from tests.utils import ensure_users, reset_test_database
from txwtf.core import oidc_flow
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import OIDCToken


class TestUpdateOIDCClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._engine = get_engine(
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://",
            use_null_pool=True,
        )
        self.addAsyncCleanup(self._engine.dispose)
        # The users the tests issue tokens for (oidc_token.user_id is a
        # foreign key that PostgreSQL and MySQL enforce).
        await ensure_users(self._engine, 1)

    async def _client(self, name="rp", uris=None, **kw):
        async with get_session(self._engine) as session:
            cid, secret = await oidc_flow.register_oidc_client(
                session, name, uris or ["https://rp.example/cb"], **kw
            )
        return cid, secret

    async def _get(self, client_id):
        async with get_session(self._engine) as session:
            return await oidc_flow.get_oidc_client(session, client_id)

    # -- the point of the feature -----------------------------------------

    async def test_a_redirect_uri_typo_can_be_fixed_without_re_registering(self):
        cid, _ = await self._client(uris=["https://rp.example/callbcak"])
        async with get_session(self._engine) as session:
            updated = await oidc_flow.update_oidc_client(
                session, cid, redirect_uris=["https://rp.example/callback"]
            )
        self.assertIsNotNone(updated)
        self.assertEqual(
            oidc_flow.client_redirect_uris(await self._get(cid)),
            ["https://rp.example/callback"],
        )

    async def test_the_client_id_and_secret_survive_an_edit(self):
        """The whole point: the relying party's configuration keeps working."""
        from werkzeug.security import check_password_hash

        cid, secret = await self._client()
        hash_before = (await self._get(cid)).client_secret_hash

        async with get_session(self._engine) as session:
            await oidc_flow.update_oidc_client(session, cid, client_name="renamed")

        after = await self._get(cid)
        self.assertEqual(after.client_id, cid, "client_id changed")
        self.assertEqual(after.client_secret_hash, hash_before, "secret changed")
        self.assertTrue(check_password_hash(after.client_secret_hash, secret))

    async def test_an_edit_does_not_revoke_tokens(self):
        """Metadata edits are not a security event.

        Narrowing redirect_uris stops future authorizations going anywhere
        new, but a token already issued was obtained under a redirect URI that
        was legitimate when it was used.
        """
        cid, _ = await self._client(
            uris=["https://a.example/cb", "https://b.example/cb"]
        )
        async with get_session(self._engine) as session:
            await oidc_flow.issue_access_token(session, cid, 1, "openid")

        async with get_session(self._engine) as session:
            await oidc_flow.update_oidc_client(
                session, cid, redirect_uris=["https://a.example/cb"]
            )

        async with get_session(self._engine) as session:
            live = (
                await session.exec(
                    select(OIDCToken).where(
                        OIDCToken.client_id == cid,
                        OIDCToken.revoked == False,  # noqa: E712
                    )
                )
            ).all()
        self.assertEqual(len(live), 1, "an edit revoked a token")

    # -- partial semantics -------------------------------------------------

    async def test_omitted_fields_are_left_alone(self):
        cid, _ = await self._client("original", uris=["https://rp.example/cb"])
        async with get_session(self._engine) as session:
            await oidc_flow.update_oidc_client(session, cid, client_name="new name")
        c = await self._get(cid)
        self.assertEqual(c.client_name, "new name")
        self.assertEqual(oidc_flow.client_redirect_uris(c), ["https://rp.example/cb"])

    async def test_empty_backchannel_uri_clears_it_but_omitting_does_not(self):
        # These are genuinely different intents and must not collapse.
        cid, _ = await self._client(backchannel_logout_uri="https://rp.example/bc")

        async with get_session(self._engine) as session:
            await oidc_flow.update_oidc_client(session, cid, client_name="x")
        self.assertEqual(
            (await self._get(cid)).backchannel_logout_uri,
            "https://rp.example/bc",
            "omitting the field cleared it",
        )

        async with get_session(self._engine) as session:
            await oidc_flow.update_oidc_client(session, cid, backchannel_logout_uri="")
        self.assertIsNone(
            (await self._get(cid)).backchannel_logout_uri,
            "an empty string did not clear it",
        )

    # -- refusals ----------------------------------------------------------

    async def test_an_invalid_redirect_uri_is_refused_and_changes_nothing(self):
        cid, _ = await self._client(uris=["https://rp.example/cb"])
        for bad in [
            "javascript:alert(1)",
            "http://evil.example/cb",
            "https://rp.example/cb#frag",
            "https://*.example/cb",
        ]:
            with self.subTest(uri=bad):
                async with get_session(self._engine) as session:
                    with self.assertRaises(ValueError):
                        await oidc_flow.update_oidc_client(
                            session, cid, redirect_uris=[bad]
                        )
        self.assertEqual(
            oidc_flow.client_redirect_uris(await self._get(cid)),
            ["https://rp.example/cb"],
            "a refused edit still mutated the client",
        )

    async def test_a_non_routable_backchannel_uri_is_refused(self):
        cid, _ = await self._client()
        async with get_session(self._engine) as session:
            with self.assertRaises(ValueError):
                await oidc_flow.update_oidc_client(
                    session, cid, backchannel_logout_uri="https://10.0.0.5/bc"
                )

    async def test_a_blank_name_is_refused(self):
        # The name is what a user sees on the consent screen.
        cid, _ = await self._client()
        async with get_session(self._engine) as session:
            with self.assertRaises(ValueError):
                await oidc_flow.update_oidc_client(session, cid, client_name="   ")

    async def test_an_unknown_client_is_none_not_an_error(self):
        async with get_session(self._engine) as session:
            self.assertIsNone(
                await oidc_flow.update_oidc_client(session, "nope", client_name="x")
            )

    async def test_a_no_op_edit_is_harmless(self):
        cid, _ = await self._client("same")
        async with get_session(self._engine) as session:
            c = await oidc_flow.update_oidc_client(session, cid, client_name="same")
        self.assertIsNotNone(c)
        self.assertEqual(c.client_name, "same")

    async def test_the_edit_is_audited_with_what_changed(self):
        from txwtf.core.codes import SystemLogEventCode
        from txwtf.core.model import SystemLog

        cid, _ = await self._client()
        async with get_session(self._engine) as session:
            await oidc_flow.update_oidc_client(
                session,
                cid,
                client_name="audited",
                redirect_uris=["https://x.example/cb"],
            )
        async with get_session(self._engine) as session:
            rows = (
                await session.exec(
                    select(SystemLog).where(
                        SystemLog.event_code
                        == int(SystemLogEventCode.OIDCClientUpdated)
                    )
                )
            ).all()
        self.assertTrue(rows, "the edit was not audited")
        desc = rows[-1].event_desc
        self.assertIn("client_name", desc)
        self.assertIn("redirect_uris", desc)


if __name__ == "__main__":
    unittest.main()
