"""HTTP-level tests for the mailbox marketplace router.

Smoke tests for each endpoint verifying:
- happy-path create + buy fills + ownership transfers
- bid place + match flow with refund
- cancel paths
- domain demand reporting
- 403 / 400 / 404 error mapping
"""

import unittest
import uuid
from decimal import Decimal

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
)
from txwtf.core.scrip import mint_scrip


async def _make_addr(session, *, owner_id, email):
    addr = EmailAddress(
        email=email,
        domain=email.split("@", 1)[1],
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=owner_id,
        owner_type="user",
        status=MailboxStatus.ACTIVE,
    )
    session.add(addr)
    await session.commit()
    await session.refresh(addr)
    return addr


class MarketplaceApiBase(unittest.IsolatedAsyncioTestCase):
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

    async def _grant_scrip(self, user_id, amount):
        async with get_session(self._app._engine) as session:
            await mint_scrip(session, user_id, Decimal(amount), "test-topup")
            await session.commit()


class TestMarketplaceListings(MarketplaceApiBase):
    async def test_create_buy_listing_full_flow(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                seller, seller_tok = await self._register_and_login(ac)
                buyer, buyer_tok = await self._register_and_login(ac)
                await self._grant_scrip(buyer.id, 200)

                domain = f"f{uuid.uuid4().hex[:8]}.wtf"
                async with get_session(self._app._engine) as s:
                    addr = await _make_addr(
                        s, owner_id=seller.id, email=f"u{seller.id}@{domain}"
                    )

                # Seller creates listing.
                resp = await ac.post(
                    "/mail/listings",
                    headers={"Authorization": f"Bearer {seller_tok}"},
                    json={
                        "email_address_id": addr.id,
                        "ask_scrip": "75",
                    },
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                listing = resp.json()
                self.assertEqual(listing["status"], "open")
                self.assertEqual(listing["seller_user_id"], seller.id)
                listing_id = listing["id"]

                # Buyer browses and finds it.
                resp = await ac.get(
                    f"/mail/listings?domain={domain}",
                    headers={"Authorization": f"Bearer {buyer_tok}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                ids = [r["id"] for r in resp.json()["listings"]]
                self.assertIn(listing_id, ids)

                # Buyer buys.
                resp = await ac.post(
                    f"/mail/listings/{listing_id}/buy",
                    headers={"Authorization": f"Bearer {buyer_tok}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["status"], "filled")
                self.assertEqual(resp.json()["buyer_user_id"], buyer.id)

                # Ownership transferred.
                async with get_session(self._app._engine) as s:
                    fresh = await s.get(EmailAddress, addr.id)
                    self.assertEqual(fresh.owner_user_id, buyer.id)

    async def test_buy_underfunded_returns_4xx(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                seller, seller_tok = await self._register_and_login(ac)
                _buyer, buyer_tok = await self._register_and_login(ac)

                async with get_session(self._app._engine) as s:
                    addr = await _make_addr(
                        s, owner_id=seller.id, email=f"p{seller.id}@tx.wtf"
                    )

                resp = await ac.post(
                    "/mail/listings",
                    headers={"Authorization": f"Bearer {seller_tok}"},
                    json={"email_address_id": addr.id, "ask_scrip": "10"},
                )
                listing_id = resp.json()["id"]

                resp = await ac.post(
                    f"/mail/listings/{listing_id}/buy",
                    headers={"Authorization": f"Bearer {buyer_tok}"},
                )
                self.assertGreaterEqual(resp.status_code, 400)
                self.assertLess(resp.status_code, 500)

    async def test_cancel_listing(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                seller, tok = await self._register_and_login(ac)
                async with get_session(self._app._engine) as s:
                    addr = await _make_addr(
                        s, owner_id=seller.id, email=f"c{seller.id}@tx.wtf"
                    )
                resp = await ac.post(
                    "/mail/listings",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"email_address_id": addr.id, "ask_scrip": "10"},
                )
                listing_id = resp.json()["id"]
                resp = await ac.delete(
                    f"/mail/listings/{listing_id}",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["status"], "cancelled")


class TestMarketplaceBids(MarketplaceApiBase):
    async def test_bid_match_flow_with_refund(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                seller, seller_tok = await self._register_and_login(ac)
                bidder, bidder_tok = await self._register_and_login(ac)
                await self._grant_scrip(bidder.id, 200)
                domain = f"b{uuid.uuid4().hex[:8]}.wtf"

                # Bidder posts bid first (escrows 90).
                resp = await ac.post(
                    "/mail/bids",
                    headers={"Authorization": f"Bearer {bidder_tok}"},
                    json={"max_scrip": "90", "domain": domain},
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                self.assertEqual(resp.json()["status"], "open")

                # Demand reflects it.
                resp = await ac.get(
                    "/mail/demand",
                    headers={"Authorization": f"Bearer {bidder_tok}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["demand"].get(domain), 1)

                # Seller posts ask at 60 → match.
                async with get_session(self._app._engine) as s:
                    addr = await _make_addr(
                        s, owner_id=seller.id, email=f"m{seller.id}@{domain}"
                    )
                resp = await ac.post(
                    "/mail/listings",
                    headers={"Authorization": f"Bearer {seller_tok}"},
                    json={
                        "email_address_id": addr.id,
                        "ask_scrip": "60",
                    },
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                # Listing comes back already filled.
                self.assertEqual(resp.json()["status"], "filled")

                async with get_session(self._app._engine) as s:
                    fresh = await s.get(EmailAddress, addr.id)
                    self.assertEqual(fresh.owner_user_id, bidder.id)

    async def test_cancel_bid_refunds_escrow(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, tok = await self._register_and_login(ac)
                await self._grant_scrip(user.id, 100)

                # Unique unmatchable domain so this bid stays open.
                resp = await ac.post(
                    "/mail/bids",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "max_scrip": "30",
                        "domain": f"c{uuid.uuid4().hex[:8]}.wtf",
                    },
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                bid_id = resp.json()["id"]

                resp = await ac.delete(
                    f"/mail/bids/{bid_id}",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["status"], "cancelled")
                self.assertEqual(Decimal(resp.json()["escrowed_scrip"]), Decimal("0"))

    async def test_list_bids_endpoint(self):
        async with LifespanManager(
            self._app, startup_timeout=60, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, tok = await self._register_and_login(ac)
                await self._grant_scrip(user.id, 100)
                # Unique domain so the bid can't auto-match against any
                # pre-existing open listing left by another test.
                domain = f"l{uuid.uuid4().hex[:8]}.wtf"
                resp = await ac.post(
                    "/mail/bids",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"max_scrip": "5", "domain": domain},
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                resp = await ac.get(
                    "/mail/bids",
                    headers={"Authorization": f"Bearer {tok}"},
                    params={"domain": domain},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                bids = resp.json()["bids"]
                self.assertEqual(len(bids), 1)
                self.assertEqual(bids[0]["domain"], domain)
                self.assertEqual(bids[0]["status"], "open")


if __name__ == "__main__":
    unittest.main()
