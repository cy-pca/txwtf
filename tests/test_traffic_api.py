"""
Tests for TA3 of docs/roadmap/TRAFFIC_ANALYTICS.md: the traffic admin API.

- ``/admin/traffic/live``, ``/series`` and ``/top`` need StatsTrafficView;
- live sums the last complete minute across nodes, with WebSocket
  connections per node;
- a series read takes a coarse tier up to its rollup watermark and the finer
  tier after it, counting each event once;
- top ranks label values with their shares;
- the SDK's ``client.traffic`` calls them.
"""

import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
from asgi_lifespan import LifespanManager

from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
    set_setting,
)
from txwtf.core import traffic
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import GroupError
from txwtf.core.model import TrafficPoint1h, TrafficPoint1m, TrafficPoint10s

try:
    from txwtf_client import TxwtfClient
except ImportError:  # the SDK isn't installed in every environment
    TxwtfClient = None


def _point(model, series, labels, when, count=1, total=None, lo=None, hi=None):
    total = float(count) if total is None else total
    return model(
        series=series,
        labels=labels,
        bucket_start=when,
        count=count,
        sum=total,
        min=lo if lo is not None else total / max(count, 1),
        max=hi if hi is not None else total / max(count, 1),
    )


class _AppCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        # Read only the rows the tests seed. The app's own requests (the
        # login below, the API calls) would otherwise be counted, and every
        # request-log flush samples connections.live; where the log flushes
        # in the background (every 2 s on PostgreSQL and MySQL), a flush
        # that crossed a 10 s boundary during setup wrote those rows into
        # the windows the tests read. Detached before the lifespan starts,
        # the counters are never flushed, so no write can be in flight.
        # (Background jobs, the rollup's sessions.active sample included,
        # are off in tests: TXWTF_DISABLE_BG_JOBS in conftest.py.)
        self._app._request_log_writer.traffic = None
        self._lifespan = LifespanManager(self._app, startup_timeout=30)
        await self._lifespan.__aenter__()
        self.engine = self._app._engine
        # The first account registered is made an admin.
        self.admin = await self._account(admin=True)
        self.admin_headers = await self._headers(self.admin)
        self.now = datetime.now(timezone.utc)

    async def asyncTearDown(self):
        await self._lifespan.__aexit__(None, None, None)

    def _client(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._lifespan.app),
            base_url="http://test",
        )

    async def _account(self, admin=False):
        fake = gen_user()
        username = f"{fake.username[:16]}_{uuid4().hex[:8]}"
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            user = await register_user(
                session,
                username,
                fake.password,
                fake.password,
                fake.name,
                f"{uuid4().hex[:8]}_{fake.email}",
                add_user_to_default_group=True,
            )
            if admin:
                group = await get_or_create_admin_group(session)
                try:
                    await add_user_to_group(session, group.id, user.id)
                except GroupError:
                    pass  # the first account is put in the admin group anyway
            return {"id": user.id, "username": username, "password": fake.password}

    async def _headers(self, account):
        async with self._client() as ac:
            resp = await ac.post(
                "/user/login",
                json={"username": account["username"], "password": account["password"]},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        return {"Authorization": f"Bearer {resp.json()['token']}"}

    async def _add(self, rows):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            session.add_all(rows)
            await session.commit()

    async def _get(self, path, headers=None, **params):
        async with self._client() as ac:
            return await ac.get(
                path,
                params=params,
                headers=self.admin_headers if headers is None else headers,
            )


class TestPermissions(_AppCase):
    async def test_needs_stats_traffic_view(self):
        user = await self._account()
        headers = await self._headers(user)
        for path, params in (
            ("/admin/traffic/live", {}),
            ("/admin/traffic/series", {"name": "requests"}),
            ("/admin/traffic/top", {"by": "country"}),
        ):
            resp = await self._get(path, headers=headers, **params)
            self.assertEqual(resp.status_code, 403, (path, resp.text))
            resp = await self._get(path, headers={}, **params)
            self.assertIn(resp.status_code, (401, 403), path)
            resp = await self._get(path, **params)
            self.assertEqual(resp.status_code, 200, (path, resp.text))


class TestLive(_AppCase):
    async def test_last_complete_minute(self):
        # A fixed clock: the endpoint reads the time when the request
        # arrives, which on a slow run is more than a bucket after setup.
        now = datetime(2026, 1, 1, 12, 0, 5, tzinfo=timezone.utc)
        end = traffic.floor_time(now, 10) - timedelta(seconds=10)
        inside = end - timedelta(seconds=30)
        outside = end + timedelta(seconds=5)  # the bucket still being written
        await self._add(
            [
                # two nodes' rows for the same bucket
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=user,method=GET,status_class=2xx",
                    inside,
                    40,
                ),
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=user,method=GET,status_class=2xx",
                    inside,
                    20,
                ),
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=social,method=GET,status_class=5xx",
                    inside,
                    6,
                ),
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=user,method=GET,status_class=2xx",
                    outside,
                    999,
                ),
                _point(
                    TrafficPoint10s,
                    "latency_ms",
                    "group=user",
                    inside,
                    2,
                    30.0,
                    10.0,
                    20.0,
                ),
                _point(
                    TrafficPoint10s,
                    "bytes.out",
                    "group=user,proto=http",
                    inside,
                    2,
                    6000.0,
                ),
                _point(
                    TrafficPoint10s, "logins", "method=password,result=fail", inside, 3
                ),
                _point(TrafficPoint10s, "refusals", "reason=country", inside, 2),
                # node a: samples 4 and 6 (average 5); node b: 7
                _point(
                    TrafficPoint10s,
                    "connections.live",
                    "node=a,proto=ws",
                    inside,
                    2,
                    10.0,
                    4.0,
                    6.0,
                ),
                _point(
                    TrafficPoint10s,
                    "connections.live",
                    "node=b,proto=ws",
                    inside,
                    1,
                    7.0,
                ),
                _point(TrafficPoint10s, "sessions.active", "", inside, 1, 12.0),
            ]
        )
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            live = await traffic.live(session, now=now)
        self.assertEqual(live["requests"], 66)
        self.assertAlmostEqual(live["requests_per_second"], 66 / 60)
        self.assertEqual(live["requests_by_status_class"], {"2xx": 60, "5xx": 6})
        self.assertEqual(live["latency_ms_avg"], 15.0)
        self.assertEqual(live["latency_ms_max"], 20.0)
        self.assertAlmostEqual(live["bytes_out_per_second"], 100.0)
        self.assertEqual(live["logins"], {"fail": 3})
        self.assertEqual(live["refusals"], {"country": 2})
        self.assertEqual(live["connections_live"], 12.0)
        self.assertEqual(live["connections_live_by_node"], {"a": 5.0, "b": 7.0})
        self.assertEqual(live["sessions_active"], 12.0)

    async def test_endpoint(self):
        resp = await self._get("/admin/traffic/live")
        self.assertEqual(resp.status_code, 200, resp.text)
        live = resp.json()
        self.assertEqual(live["window_seconds"], 60)
        self.assertEqual(live["requests"], 0)
        self.assertEqual(live["connections_live"], 0.0)


class TestSeries(_AppCase):
    async def test_group_filter_and_values(self):
        t = traffic.floor_time(self.now - timedelta(minutes=10), 10)
        await self._add(
            [
                _point(
                    TrafficPoint10s, "requests", "group=user,status_class=2xx", t, 5
                ),
                _point(
                    TrafficPoint10s, "requests", "group=user,status_class=4xx", t, 2
                ),
                _point(
                    TrafficPoint10s, "requests", "group=social,status_class=2xx", t, 3
                ),
                _point(TrafficPoint10s, "latency_ms", "group=user", t, 4, 100.0),
            ]
        )
        resp = await self._get(
            "/admin/traffic/series", name="requests", group_by="status_class"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual((body["kind"], body["step"]), ("count", "10s"))
        self.assertEqual(
            {p["labels"]["status_class"]: p["value"] for p in body["points"]},
            {"2xx": 8.0, "4xx": 2.0},
        )
        body = (
            await self._get(
                "/admin/traffic/series", name="requests", labels="group=user"
            )
        ).json()
        self.assertEqual([p["value"] for p in body["points"]], [7.0])
        body = (await self._get("/admin/traffic/series", name="latency_ms")).json()
        self.assertEqual((body["kind"], body["points"][0]["value"]), ("mean", 25.0))

    async def test_node_gauge(self):
        t = traffic.floor_time(self.now - timedelta(minutes=5), 10)
        await self._add(
            [
                _point(
                    TrafficPoint10s, "connections.live", "node=a,proto=ws", t, 2, 10.0
                ),
                _point(
                    TrafficPoint10s, "connections.live", "node=b,proto=ws", t, 1, 3.0
                ),
            ]
        )
        body = (
            await self._get("/admin/traffic/series", name="connections.live")
        ).json()
        self.assertEqual([p["value"] for p in body["points"]], [8.0])
        body = (
            await self._get(
                "/admin/traffic/series", name="connections.live", group_by="node"
            )
        ).json()
        self.assertEqual(
            {p["labels"]["node"]: p["value"] for p in body["points"]},
            {"a": 5.0, "b": 3.0},
        )

    async def test_node_gauge_peak(self):
        t = traffic.floor_time(self.now - timedelta(minutes=5), 10)
        await self._add(
            [
                # node a: samples 2 and 8 (average 5, peak 8); node b: 3
                _point(
                    TrafficPoint10s,
                    "connections.live",
                    "node=a,proto=ws",
                    t,
                    2,
                    10.0,
                    2.0,
                    8.0,
                ),
                _point(
                    TrafficPoint10s, "connections.live", "node=b,proto=ws", t, 1, 3.0
                ),
            ]
        )
        body = (
            await self._get("/admin/traffic/series", name="connections.live")
        ).json()
        self.assertEqual(
            [(p["value"], p["max"]) for p in body["points"]], [(8.0, 11.0)]
        )
        body = (
            await self._get(
                "/admin/traffic/series", name="connections.live", group_by="node"
            )
        ).json()
        self.assertEqual(
            {p["labels"]["node"]: (p["value"], p["max"]) for p in body["points"]},
            {"a": (5.0, 8.0), "b": (3.0, 3.0)},
        )

    async def test_step_1d_folds_hours_by_day(self):
        day = traffic.floor_time(self.now - timedelta(days=3), 86400)
        await self._add(
            [
                _point(TrafficPoint1h, "requests", "group=user", day, 4),
                _point(
                    TrafficPoint1h,
                    "requests",
                    "group=user",
                    day + timedelta(hours=5),
                    6,
                ),
                _point(
                    TrafficPoint1h,
                    "requests",
                    "group=user",
                    day + timedelta(days=1, hours=2),
                    1,
                ),
            ]
        )
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            mark = traffic.floor_time(self.now, 3600)
            await set_setting(session, "traffic", "rollup", "tier_1h", mark.isoformat())
        frm = (day - timedelta(days=1)).isoformat()
        body = (
            await self._get(
                "/admin/traffic/series",
                name="requests",
                step="1d",
                **{"from": frm, "to": mark.isoformat()},
            )
        ).json()
        self.assertEqual(body["step"], "1d")
        self.assertEqual(
            [(p["t"], p["value"]) for p in body["points"]],
            [
                (day.isoformat(), 10.0),
                ((day + timedelta(days=1)).isoformat(), 1.0),
            ],
        )

    async def test_auto_takes_days_past_the_point_cap(self):
        to = self.now
        frm = to - timedelta(days=400)  # 9600 hours
        resp = await self._get(
            "/admin/traffic/series",
            name="requests",
            **{"from": frm.isoformat(), "to": to.isoformat()},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["step"], "1d")
        resp = await self._get(
            "/admin/traffic/series",
            name="requests",
            step="1h",
            **{"from": frm.isoformat(), "to": to.isoformat()},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("1d", resp.json()["detail"])

    async def test_coarse_tier_then_finer_after_the_watermark(self):
        mark = traffic.floor_time(self.now - timedelta(minutes=30), 60)
        before = mark - timedelta(minutes=10)
        after = mark + timedelta(minutes=5)
        await self._add(
            [
                # folded already: in both tiers, so must be counted once
                _point(TrafficPoint10s, "requests", "group=user", before, 4),
                _point(TrafficPoint1m, "requests", "group=user", before, 4),
                # not folded yet: only in the 10 s tier
                _point(TrafficPoint10s, "requests", "group=user", after, 3),
                _point(
                    TrafficPoint10s,
                    "requests",
                    "group=user",
                    after + timedelta(seconds=10),
                    2,
                ),
            ]
        )
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            await set_setting(session, "traffic", "rollup", "tier_1m", mark.isoformat())
        body = (
            await self._get(
                "/admin/traffic/series",
                name="requests",
                step="1m",
                **{
                    "from": (mark - timedelta(hours=1)).isoformat(),
                    "to": self.now.isoformat(),
                },
            )
        ).json()
        self.assertEqual(
            [(p["t"], p["value"]) for p in body["points"]],
            [(before.isoformat(), 4.0), (after.isoformat(), 5.0)],
        )

    async def test_bad_requests(self):
        for params in (
            {"name": "nope"},
            {"name": "requests", "step": "5m"},
            {"name": "requests", "step": "10s", "from": "2020-01-01T00:00:00Z"},
            {"name": "requests", "from": "yesterday"},
            {"name": "requests", "labels": "group"},
            {
                "name": "requests",
                "from": "2030-01-02T00:00:00Z",
                "to": "2030-01-01T00:00:00Z",
            },
        ):
            resp = await self._get("/admin/traffic/series", **params)
            self.assertEqual(resp.status_code, 400, (params, resp.text))


class TestTop(_AppCase):
    async def test_countries_with_shares(self):
        t = traffic.floor_time(self.now - timedelta(minutes=20), 10)
        await self._add(
            [
                _point(TrafficPoint10s, "requests.geo", "country=US", t, 6),
                _point(TrafficPoint10s, "requests.geo", "country=US", t, 3),
                _point(TrafficPoint10s, "requests.geo", "country=NL", t, 1),
                _point(
                    TrafficPoint10s,
                    "requests.geo",
                    "country=US",
                    self.now - timedelta(hours=30),
                    50,
                ),
            ]
        )
        resp = await self._get("/admin/traffic/top", by="country", hours=24, limit=5)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["total"], 10)
        self.assertEqual(
            [(e["value"], e["count"], e["share"]) for e in body["entries"]],
            [("US", 9, 0.9), ("NL", 1, 0.1)],
        )

    async def test_labels_filter(self):
        t = traffic.floor_time(self.now - timedelta(minutes=20), 10)
        await self._add(
            [
                _point(
                    TrafficPoint10s, "requests.geo", "country=US,region=US-TX", t, 5
                ),
                _point(
                    TrafficPoint10s, "requests.geo", "country=US,region=US-CA", t, 2
                ),
                _point(
                    TrafficPoint10s, "requests.geo", "country=CA,region=CA-ON", t, 9
                ),
            ]
        )
        body = (
            await self._get("/admin/traffic/top", by="region", labels="country=US")
        ).json()
        self.assertEqual(body["total"], 7)
        self.assertEqual(
            [(e["value"], e["count"]) for e in body["entries"]],
            [("US-TX", 5), ("US-CA", 2)],
        )
        resp = await self._get("/admin/traffic/top", by="region", labels="country")
        self.assertEqual(resp.status_code, 400)

    async def test_unknown_dimension(self):
        resp = await self._get("/admin/traffic/top", by="browser")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("client", resp.json()["detail"])


@unittest.skipIf(TxwtfClient is None, "txwtf_client isn't installed")
class TestClient(_AppCase):
    async def test_sdk_methods(self):
        t = traffic.floor_time(self.now - timedelta(minutes=3), 10)
        await self._add(
            [_point(TrafficPoint10s, "refusals", "reason=rate_limit", t, 4)]
        )
        client = TxwtfClient(
            "http://test", token=self.admin_headers["Authorization"][7:]
        )
        client.client = self._client()
        try:
            live = await client.traffic.live()
            self.assertIn("requests_per_second", live)
            series = await client.traffic.series(
                "refusals", labels={"reason": "rate_limit"}, group_by=["reason"]
            )
            self.assertEqual([p["value"] for p in series["points"]], [4.0])
            top = await client.traffic.top("refusal_reason", hours=1)
            self.assertEqual(top["entries"][0]["value"], "rate_limit")
            top = await client.traffic.top(
                "refusal_reason", hours=1, labels={"reason": "country"}
            )
            self.assertEqual(top["total"], 0)
            policy = await client.traffic.get_country_policy()
            self.assertEqual(policy["mode"], "off")
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
