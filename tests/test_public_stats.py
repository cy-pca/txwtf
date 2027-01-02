"""
Tests for TA7 of docs/roadmap/TRAFFIC_ANALYTICS.md: the public traffic figures.

- ``/stats/public`` needs no login and serves rates, live counts, countries
  and requests per day from the traffic series, cached for 60 s;
- a country is listed only with at least ``min_clients`` distinct clients in
  the window, counted per country and hour (Valkey HyperLogLogs, or in
  process); the rest fold into ``other``;
- ``/admin/traffic/public`` turns it off, hides sections and sets the
  threshold (TrafficPublicStatsGet/Set);
- the SDK's ``client.traffic`` calls them.

The Valkey cases use ``TXWTF_REDIS_URL`` when it is set (the SQLite and MySQL
lanes run a Valkey), else fakeredis, and are skipped without either.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone

from tests.test_traffic_api import TxwtfClient, _AppCase, _point
from txwtf.api.ratelimit import resolve_tier
from txwtf.core import public_stats as ps
from txwtf.core import traffic
from txwtf.core.model import TrafficPoint1h, TrafficPoint10s


async def _make_redis():
    """A connected async Valkey client, or None if none is available."""
    url = os.environ.get("TXWTF_REDIS_URL")
    if url:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(url, decode_responses=True)
            await client.ping()
            return client
        except Exception:
            pass
    try:
        import fakeredis.aioredis as fakeaioredis

        client = fakeaioredis.FakeRedis(decode_responses=True)
        await client.ping()
        return client
    except Exception:
        return None


def _addrs(prefix, n):
    return [f"{prefix}.{i}" for i in range(n)]


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        config = ps.config_from_dict({})
        self.assertTrue(config.enabled)
        self.assertEqual(config.min_clients, 10)
        self.assertEqual(config.sections, list(ps.SECTIONS))

    def test_validation(self):
        for bad in (
            {"hidden_sections": ["nope"]},
            {"min_clients": 1},
            {"min_clients": ps.MAX_MIN_CLIENTS + 1},
            {"min_clients": True},
            {"min_clients": "10"},
            {"max_countries": 0},
        ):
            with self.assertRaises(ValueError, msg=bad):
                ps.config_from_dict(bad)

    def test_hidden_sections_keep_order(self):
        config = ps.config_from_dict({"hidden_sections": ["daily", "rates"]})
        self.assertEqual(config.sections, ["live", "countries"])
        self.assertEqual(config.to_dict()["hidden_sections"], ["rates", "daily"])


class TestDistinctClientsLocal(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clients = ps.DistinctClients(redis=None)
        self.now = datetime(2026, 12, 4, 12, 30, tzinfo=timezone.utc)

    async def test_counts_distinct_addresses(self):
        for addr in _addrs("10.0.0", 9) + ["10.0.0.1"] * 5:
            self.clients.observe("DE", addr, self.now)
        self.clients.observe("DE", None, self.now)  # no address: not a client
        hours = ps.window_hours(self.now, 24)
        self.assertEqual((await self.clients.counts(["DE"], hours))["DE"], 9)
        await self.clients.flush(self.now)
        self.assertEqual((await self.clients.counts(["DE"], hours))["DE"], 9)
        self.assertEqual(self.clients.backend, "local")

    async def test_an_ipv6_client_is_its_64(self):
        # Addresses rotating within one /64 are one client; ten /64s are ten.
        for i in range(30):
            self.clients.observe("SE", "2001:db8:5:1::{:x}".format(i + 1), self.now)
        for i in range(10):
            self.clients.observe("NO", "2001:db8:6:{:x}::1".format(i), self.now)
        self.clients.observe("NO", "2001:db8:6:0:ffff::9", self.now)
        hours = ps.window_hours(self.now, 1)
        counts = await self.clients.counts(["SE", "NO"], hours)
        self.assertEqual(counts, {"SE": 1, "NO": 10})

    async def test_a_mapped_address_is_its_ipv4_client(self):
        self.clients.observe("DK", "203.0.113.5", self.now)
        self.clients.observe("DK", "::ffff:203.0.113.5", self.now)
        counts = await self.clients.counts(["DK"], ps.window_hours(self.now, 1))
        self.assertEqual(counts["DK"], 1)

    async def test_window_is_a_union_of_hours(self):
        earlier = self.now - timedelta(hours=3)
        for addr in _addrs("10.0.1", 6):
            self.clients.observe("FR", addr, earlier)
        for addr in _addrs("10.0.1", 8):  # six of them seen again
            self.clients.observe("FR", addr, self.now)
        await self.clients.flush(self.now)
        counts = await self.clients.counts(["FR"], ps.window_hours(self.now, 24))
        self.assertEqual(counts["FR"], 8)
        # A window of the current hour only.
        counts = await self.clients.counts(["FR"], ps.window_hours(self.now, 1))
        self.assertEqual(counts["FR"], 8)
        counts = await self.clients.counts(["FR"], ps.window_hours(earlier, 1))
        self.assertEqual(counts["FR"], 6)

    async def test_old_hours_are_pruned(self):
        old = self.now - timedelta(hours=ps.CLIENT_HOURS_KEPT + 2)
        for addr in _addrs("10.0.2", 3):
            self.clients.observe("IT", addr, old)
        await self.clients.flush(old)
        await self.clients.flush(self.now)
        counts = await self.clients.counts(["IT"], ps.window_hours(old, 1))
        self.assertEqual(counts["IT"], 0)

    async def test_capped_per_country_and_hour(self):
        for addr in _addrs("10.1", ps.MAX_MIN_CLIENTS + 50):
            self.clients.observe("US", addr, self.now)
        await self.clients.flush(self.now)
        counts = await self.clients.counts(["US"], ps.window_hours(self.now, 1))
        self.assertEqual(counts["US"], ps.MAX_MIN_CLIENTS)

    async def test_hashes_addresses(self):
        self.clients.observe("DE", "192.0.2.7", self.now)
        members = next(iter(self.clients._pending.values()))
        self.assertNotIn("192.0.2.7", members)
        other = ps.DistinctClients(redis=None)
        other.set_key("secret")
        self.clients.set_key("secret")
        self.assertEqual(self.clients._member("192.0.2.7"), other._member("192.0.2.7"))

    async def test_valkey_failure_keeps_counts_locally(self):
        class Broken:
            def pipeline(self, transaction=False):
                raise ConnectionError("down")

        clients = ps.DistinctClients(redis=Broken())
        for addr in _addrs("10.0.3", 4):
            clients.observe("NL", addr, self.now)
        await clients.flush(self.now)
        counts = await clients.counts(["NL"], ps.window_hours(self.now, 1))
        self.assertEqual(counts["NL"], 4)


class TestDistinctClientsValkey(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.redis = await _make_redis()
        if self.redis is None:
            self.skipTest("no Valkey or fakeredis")
        self.now = datetime.now(timezone.utc)
        self.keys = []

    async def asyncTearDown(self):
        if self.redis is not None:
            if self.keys:
                await self.redis.delete(*self.keys)
            aclose = getattr(self.redis, "aclose", None)
            await (aclose() if aclose else self.redis.close())

    def _clients(self):
        clients = ps.DistinctClients(redis=self.redis)
        clients.set_key("test")
        return clients

    async def test_pfadd_and_pfcount(self):
        clients = self._clients()
        earlier = self.now - timedelta(hours=2)
        for addr in _addrs("10.2.0", 7):
            clients.observe("SE", addr, earlier)
        for addr in _addrs("10.2.0", 12):
            clients.observe("SE", addr, self.now)
        hours = ps.window_hours(self.now, 24)
        self.keys = [ps.DistinctClients.redis_key("SE", h) for h in hours]
        self.assertEqual(await clients.flush(self.now), 2)
        self.assertEqual(clients.backend, "valkey")
        # Nothing kept in process: the counts come from Valkey.
        self.assertFalse(clients._local)
        key = ps.DistinctClients.redis_key("SE", ps.hour_of(self.now))
        ttl = await self.redis.ttl(key)
        self.assertGreater(ttl, 7 * 24 * 3600)
        # Another node, with the same key, counts the same clients once.
        other = self._clients()
        for addr in _addrs("10.2.0", 3):
            other.observe("SE", addr, self.now)
        await other.flush(self.now)
        counts = await other.counts(["SE", "NO"], hours)
        self.assertEqual(counts, {"SE": 12, "NO": 0})


class _PublicCase(_AppCase):
    async def asyncSetUp(self):
        # create_app hooks the module's instance into the traffic counters.
        self.clients = ps.DistinctClients(redis=None)
        ps.set_distinct_clients(self.clients)
        ps.invalidate_cache()
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        ps.set_distinct_clients(ps.DistinctClients())
        ps.invalidate_cache()

    def _seen(self, country, n, when=None, prefix=None):
        for addr in _addrs(prefix or f"10.{country}", n):
            self.clients.observe(country, addr, when or self.NOW)

    async def _public(self, **kwargs):
        ps.invalidate_cache()
        return await self._get("/stats/public", headers={}, **kwargs)

    # A fixed clock: on a slow run the endpoint's own clock is well past the
    # test's, so the exact figures are checked through compute().
    NOW = datetime(2026, 1, 1, 12, 0, 5, tzinfo=timezone.utc)

    async def _compute(self, now=None, config=None):
        from txwtf.core.db import SYSTEM_USER_ID, get_session

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            return await ps.compute(
                session,
                config or ps.PublicStatsConfig(),
                now=now or self.NOW,
                clients=self.clients,
            )

    async def _put_config(self, **body):
        async with self._client() as ac:
            return await ac.put(
                "/admin/traffic/public", json=body, headers=self.admin_headers
            )


class TestPublicStats(_PublicCase):
    async def test_no_login_and_all_sections(self):
        resp = await self._public()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("max-age=", resp.headers["cache-control"])
        body = resp.json()
        self.assertEqual(body["sections"], list(ps.SECTIONS))
        for name in ps.SECTIONS:
            self.assertIsNotNone(body[name], name)
        self.assertEqual(len(body["daily"]), ps.DAILY_DAYS)
        self.assertEqual(body["countries"]["min_clients"], 10)

    async def test_rates(self):
        end = traffic.floor_time(self.NOW, 10) - timedelta(seconds=10)
        await self._add(
            [
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=social",
                    end - timedelta(seconds=20),
                    30,
                ),
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=user",
                    end - timedelta(seconds=40),
                    30,
                ),
                # The bucket still being written is left out.
                _point(TrafficPoint10s, "requests", "group=user", end, 500),
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=social",
                    end - timedelta(minutes=30),
                    1800,
                ),
            ]
        )
        rates = (await self._compute())["rates"]
        self.assertEqual(rates["end"], end.isoformat())
        self.assertAlmostEqual(rates["per_second_minute"], 1.0)
        self.assertAlmostEqual(rates["per_second_hour"], 1860 / 3600)
        self.assertAlmostEqual(rates["per_second_day"], 1860 / 86400)
        self.assertEqual(rates["today_start"], "2026-01-01T00:00:00+00:00")
        peak = rates["peak_minute"]
        self.assertEqual(peak["requests"], 1800)
        self.assertAlmostEqual(peak["per_second"], 30.0)
        self.assertEqual(
            peak["t"], traffic.floor_time(end - timedelta(minutes=30), 60).isoformat()
        )

    async def test_daily_includes_rolled_up_days(self):
        today = self.NOW.replace(hour=0, minute=0, second=0, microsecond=0)
        await self._add(
            [
                _point(
                    TrafficPoint1h,
                    "requests",
                    "group=social",
                    today - timedelta(days=3, hours=-5),
                    500,
                ),
                _point(
                    TrafficPoint1h,
                    "requests",
                    "group=user",
                    today - timedelta(days=3, hours=-9),
                    250,
                ),
                _point(
                    TrafficPoint1h,
                    "requests",
                    "group=user",
                    today - timedelta(days=40),
                    999,
                ),
            ]
        )
        await self._set_watermark("1h", today - timedelta(hours=1))
        daily = (await self._compute())["daily"]
        self.assertEqual(len(daily), ps.DAILY_DAYS)
        by_date = {d["date"]: d["requests"] for d in daily}
        self.assertEqual(by_date["2025-12-29"], 750)
        self.assertEqual(daily[-1]["date"], "2026-01-01")
        self.assertEqual(daily[0]["date"], "2025-12-03")
        self.assertEqual(sum(by_date.values()), 750)

    async def _set_watermark(self, tier, when):
        from txwtf.core.db import SYSTEM_USER_ID, get_session

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            await traffic._set_watermark(session, tier, when)
            await session.commit()

    async def test_live_counts(self):
        from txwtf.core.request_log import flush_request_log

        # The admin's own requests make one user online.
        resp = await self._get("/user/")
        self.assertEqual(resp.status_code, 200, resp.text)
        await flush_request_log()
        live = (await self._public()).json()["live"]
        self.assertGreaterEqual(live["users_online"], 1)
        self.assertEqual(live["connections"], 0)

    async def test_cached_for_a_minute(self):
        clock = [1000.0]
        config = ps.PublicStatsConfig()
        first, age = await ps.cached_stats(self.engine, config, clock=lambda: clock[0])
        self.assertEqual(age, 0)
        clock[0] += 30
        second, age = await ps.cached_stats(self.engine, config, clock=lambda: clock[0])
        self.assertIs(second, first)
        self.assertEqual(age, 30)
        clock[0] += 31
        third, age = await ps.cached_stats(self.engine, config, clock=lambda: clock[0])
        self.assertIsNot(third, first)
        self.assertEqual(age, 0)
        # Another configuration isn't served the cached figures.
        hidden = ps.config_from_dict({"hidden_sections": ["daily"]})
        fourth, _ = await ps.cached_stats(self.engine, hidden, clock=lambda: clock[0])
        self.assertIsNone(fourth["daily"])

    async def test_rate_limit_tier(self):
        self.assertEqual(resolve_tier("GET", "/stats/public"), "public_stats")


class TestCountries(_PublicCase):
    async def _geo(self, counts, when=None):
        when = traffic.floor_time(when or self.NOW - timedelta(minutes=2), 10)
        await self._add(
            [
                _point(TrafficPoint10s, "requests.geo", f"country={c}", when, n)
                for c, n in counts.items()
            ]
        )

    async def test_threshold_folds_into_other(self):
        await self._geo({"US": 100, "DE": 50, "FR": 30, "ZZ": 20})
        self._seen("US", 10)
        self._seen("DE", 9)  # one short
        self._seen("FR", 25)
        self._seen("ZZ", 40)  # never listed
        day = (await self._compute())["countries"]["day"]
        listed = [(c["country"], c["requests"]) for c in day["countries"]]
        self.assertEqual(listed, [("US", 100), ("FR", 30)])
        self.assertEqual(day["total"], 200)
        self.assertEqual(day["other"]["requests"], 70)
        shares = sum(c["share"] for c in day["countries"]) + day["other"]["share"]
        self.assertAlmostEqual(shares, 1.0)

    async def test_week_counts_clients_across_the_week(self):
        three_days_ago = self.NOW - timedelta(days=3)
        await self._geo({"DE": 40}, when=three_days_ago)
        self._seen("DE", 6, when=three_days_ago, prefix="10.9")
        self._seen("DE", 6, prefix="10.8")
        countries = (await self._compute())["countries"]
        self.assertEqual([c["country"] for c in countries["week"]["countries"]], ["DE"])
        # The day window sees six clients, and no DE requests at all.
        self.assertEqual(countries["day"]["countries"], [])

    async def test_threshold_and_limit_are_settings(self):
        await self._geo({"US": 100, "DE": 50, "FR": 30})
        self._seen("US", 12)
        self._seen("DE", 5)
        self._seen("FR", 12)
        resp = await self._put_config(min_clients=5, max_countries=2)
        self.assertEqual(resp.status_code, 200, resp.text)
        ps.invalidate_cache()
        config = await ps.current_config(self.engine)
        self.assertEqual((config.min_clients, config.max_countries), (5, 2))
        day = (await self._compute(config=config))["countries"]["day"]
        self.assertEqual([c["country"] for c in day["countries"]], ["US", "DE"])
        self.assertEqual(day["other"]["requests"], 30)

    async def test_with_valkey(self):
        redis = await _make_redis()
        if redis is None:
            self.skipTest("no Valkey or fakeredis")
        self.clients._redis = redis
        self.clients.set_key("valkey-case")
        hours = ps.window_hours(self.NOW, ps.COUNTRY_WINDOWS["week"])
        keys = [
            ps.DistinctClients.redis_key(c, h)
            for c in ("JP", "KR", "ZZ")
            for h in hours
        ]
        try:
            await redis.delete(*keys)
            await self._geo({"JP": 80, "KR": 20})
            self._seen("JP", 11)
            self._seen("KR", 3)
            await self.clients.flush(self.NOW)
            # Sent to Valkey, not kept in process (the setup's own requests,
            # counted before Valkey was attached, are).
            self.assertFalse([k for k in self.clients._local if k[1] in ("JP", "KR")])
            day = (await self._compute())["countries"]["day"]
            self.assertEqual([c["country"] for c in day["countries"]], ["JP"])
            self.assertEqual(day["other"]["requests"], 20)
        finally:
            await redis.delete(*keys)
            aclose = getattr(redis, "aclose", None)
            await (aclose() if aclose else redis.close())

    async def test_requests_count_their_clients(self):
        # A request through the app is counted as a client of its country
        # (ZZ here: the test client's address can't be placed). The case
        # turns counting off after its setup; turn it back on.
        self._app._request_log_writer.traffic = traffic.get_traffic_counters()
        await self._get("/stats/public", headers={})
        now = datetime.now(timezone.utc)
        counts = await self.clients.counts(["ZZ"], ps.window_hours(now, 2))
        self.assertGreaterEqual(counts["ZZ"], 1)


class TestAdminConfig(_PublicCase):
    async def test_permissions(self):
        user = await self._account()
        headers = await self._headers(user)
        resp = await self._get("/admin/traffic/public", headers=headers)
        self.assertEqual(resp.status_code, 403, resp.text)
        resp = await self._get("/admin/traffic/public", headers={})
        self.assertIn(resp.status_code, (401, 403))
        async with self._client() as ac:
            resp = await ac.put(
                "/admin/traffic/public", json={"enabled": False}, headers=headers
            )
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual((await self._public()).status_code, 200)

    async def test_defaults(self):
        resp = await self._get("/admin/traffic/public")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["enabled"])
        self.assertEqual(body["hidden_sections"], [])
        self.assertEqual(body["min_clients"], 10)
        self.assertEqual(body["sections"], list(ps.SECTIONS))
        self.assertEqual(body["distinct_clients"], "local")

    async def test_turn_off(self):
        resp = await self._put_config(enabled=False)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual((await self._public()).status_code, 404)
        self.assertFalse((await self._get("/admin/traffic/public")).json()["enabled"])
        await self._put_config(enabled=True)
        self.assertEqual((await self._public()).status_code, 200)

    async def test_hide_sections(self):
        resp = await self._put_config(hidden_sections=["countries", "live"])
        self.assertEqual(resp.status_code, 200, resp.text)
        body = (await self._public()).json()
        self.assertEqual(body["sections"], ["rates", "daily"])
        self.assertIsNone(body["countries"])
        self.assertIsNone(body["live"])
        self.assertIsNotNone(body["rates"])

    async def test_invalid(self):
        for body in (
            {"hidden_sections": ["secrets"]},
            {"min_clients": 1},
            {"max_countries": 500},
        ):
            resp = await self._put_config(**body)
            self.assertEqual(resp.status_code, 400, (body, resp.text))
        self.assertTrue((await self._get("/admin/traffic/public")).json()["enabled"])


@unittest.skipIf(TxwtfClient is None, "txwtf_client isn't installed")
class TestClient(_PublicCase):
    async def test_sdk_methods(self):
        client = TxwtfClient(
            "http://test", token=self.admin_headers["Authorization"][7:]
        )
        client.client = self._client()
        try:
            stats = await client.traffic.public()
            self.assertEqual(stats["sections"], list(ps.SECTIONS))
            config = await client.traffic.set_public_config(
                enabled=True, hidden_sections=["daily"]
            )
            self.assertEqual(config["hidden_sections"], ["daily"])
            config = await client.traffic.get_public_config()
            self.assertEqual(config["hidden_sections"], ["daily"])
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
