"""
Tests for TA2 of docs/roadmap/TRAFFIC_ANALYTICS.md: the traffic series.

- a request-log row is counted into requests, latency, bytes, country,
  logins and refusals, with bounded labels;
- only complete 10-second buckets are written, except on the final flush;
- the rollup sums several nodes' rows, folds each bucket once, and keeps
  min, max and averages;
- reads sum across nodes, filter by labels and group by the ones asked for.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import ratelimit as rl
from txwtf.core import traffic
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import TrafficPoint1h, TrafficPoint1m, TrafficPoint10s
from txwtf.core.ratelimit import RatePolicy

T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)


class _Counters(traffic.TrafficCounters):
    """Counters with a settable clock."""

    def __init__(self, engine=None, groups=("user", "social", "ws")):
        super().__init__(engine, groups=groups, node="n1")
        self.now = T0

    def _now(self):
        return self.now


def _keys(counters):
    return {(series, labels) for (_, series, labels) in counters._buckets}


class TestCounting(unittest.TestCase):
    def test_a_request_row(self):
        c = _Counters()
        c.observe_request(
            {
                "endpoint": "/social/posts",
                "method": "GET",
                "status_code": 200,
                "response_time_ms": 12.5,
                "request_size": 0,
                "response_size": 900,
                "geo_country_code": "NL",
            }
        )
        self.assertEqual(
            _keys(c),
            {
                ("requests", "group=social,method=GET,status_class=2xx"),
                ("latency_ms", "group=social"),
                ("bytes.in", "group=social,proto=http"),
                ("bytes.out", "group=social,proto=http"),
                ("requests.geo", "country=NL"),
                ("clients", "family=other"),
            },
        )
        out = c._buckets[(T0, "bytes.out", "group=social,proto=http")]
        self.assertEqual((out.count, out.sum, out.max), (1, 900.0, 900.0))

    def test_unrouted_paths_and_unknown_countries(self):
        c = _Counters()
        c.observe_request(
            {"endpoint": "/wp-admin/x.php", "method": "GET", "status_code": 404}
        )
        c.observe_request({"endpoint": "/", "method": "GET", "status_code": 200})
        labels = {l for s, l in _keys(c) if s == "requests"}
        self.assertEqual(
            labels,
            {
                "group=other,method=GET,status_class=4xx",
                "group=root,method=GET,status_class=2xx",
            },
        )
        self.assertIn(("requests.geo", "country=ZZ"), _keys(c))

    def test_group_from_the_matched_route(self):
        # FastAPI 0.140+ keeps included routers out of app.routes, so the
        # group comes from the route that matched, and is remembered for
        # requests refused before routing.
        c = _Counters(groups=())
        c.observe_request(
            {"endpoint": "/user/login", "method": "POST", "status_code": 401},
            route="/login",  # as FastAPI 0.141 gives it, without the prefix
        )
        c.observe_request(
            {"endpoint": "/user/login", "method": "POST", "status_code": 429},
            "rate_limit",
        )
        c.observe_request(
            {"endpoint": "/admin/x/3", "method": "GET", "status_code": 200},
            route="/{rest:path}",
        )
        labels = {l for s, l in _keys(c) if s == "requests"}
        self.assertEqual(
            labels,
            {
                "group=user,method=POST,status_class=4xx",
                "group=other,method=GET,status_class=2xx",
            },
        )

    def test_logins_and_refusals(self):
        c = _Counters()
        c.observe_request(
            {"endpoint": "/user/login", "method": "POST", "status_code": 200}
        )
        c.observe_request(
            {"endpoint": "/user/login", "method": "POST", "status_code": 401}
        )
        c.observe_request(
            {"endpoint": "/user/login", "method": "POST", "status_code": 429},
            "rate_limit",
        )
        c.observe_request(
            {"endpoint": "/social/posts", "method": "GET", "status_code": 403},
            "country",
        )
        keys = _keys(c)
        self.assertIn(("logins", "method=password,result=ok"), keys)
        self.assertIn(("logins", "method=password,result=fail"), keys)
        refusals = {l for s, l in keys if s == "refusals"}
        self.assertEqual(
            refusals, {"reason=auth", "reason=rate_limit", "reason=country"}
        )
        fails = c._buckets[(T0, "logins", "method=password,result=fail")]
        self.assertEqual(fails.count, 1, "a rate-limited login isn't a failed password")

    def test_refusals_are_not_timed(self):
        c = _Counters()
        c.observe_request(
            {
                "endpoint": "/user/x",
                "method": "GET",
                "status_code": 200,
                "response_time_ms": 80.0,
            }
        )
        for refusal, status in (("rate_limit", 429), ("country", 403)):
            c.observe_request(
                {
                    "endpoint": "/user/x",
                    "method": "GET",
                    "status_code": status,
                    "response_time_ms": 0.0,
                },
                refusal,
            )
        latency = c._buckets[(T0, "latency_ms", "group=user")]
        self.assertEqual((latency.count, latency.min), (1, 80.0))
        requests = sum(
            agg.count for (_, s, _l), agg in c._buckets.items() if s == "requests"
        )
        self.assertEqual(requests, 3, "refusals are still requests")
        geo = c._buckets[(T0, "requests.geo", "country=ZZ")]
        self.assertEqual(geo.count, 3)

    def test_websocket_rows_and_live_gauge(self):
        c = _Counters()
        c.observe_request(
            {"endpoint": "/ws/events", "method": "WS", "status_code": 101}
        )
        c.observe_request(
            {"endpoint": "/ws/events", "method": "WS", "status_code": 403}
        )
        c.ws_opened()
        c.ws_opened()
        c.ws_closed()
        c.sample_gauges()
        keys = _keys(c)
        self.assertIn(("ws.sessions", "result=accepted"), keys)
        self.assertIn(("ws.sessions", "result=refused"), keys)
        self.assertIn(("bytes.in", "group=ws,proto=ws"), keys)
        # requests, latency, countries and clients are per HTTP request
        self.assertEqual(
            {s for s, _l in keys}
            & {"requests", "latency_ms", "requests.geo", "clients"},
            set(),
        )
        live = c._buckets[(T0, "connections.live", "node=n1,proto=ws")]
        self.assertEqual(live.max, 1.0)

    def test_labels_are_canonical(self):
        self.assertEqual(
            traffic.canonical_labels({"b": 2, "a": "x,y=z"}), "a=x_y_z,b=2"
        )
        self.assertEqual(traffic.parse_labels("a=1,b=2"), {"a": "1", "b": "2"})
        self.assertEqual(traffic.canonical_labels(None), "")


class _DB(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        self._lifespan = LifespanManager(self._app, startup_timeout=30)
        await self._lifespan.__aenter__()
        self.engine = self._app._engine

    async def asyncTearDown(self):
        await self._lifespan.__aexit__(None, None, None)

    async def _all(self, model, series=None):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            q = select(model)
            if series:
                q = q.where(model.series == series)
            return list((await s.exec(q)).all())

    async def _add(self, model, rows):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            s.add_all(model(**r) for r in rows)
            await s.commit()


class TestFlush(_DB):
    async def test_only_complete_buckets_until_final(self):
        c = _Counters(self.engine)
        c.observe("requests", {"group": "user"}, when=T0)
        c.observe("requests", {"group": "user"}, when=T0 + timedelta(seconds=15))
        c.now = T0 + timedelta(seconds=15)
        self.assertEqual(await c.flush(), 1)
        rows = await self._all(TrafficPoint10s, "requests")
        self.assertEqual([traffic._aware(r.bucket_start) for r in rows], [T0])
        self.assertEqual(await c.flush(final=True), 1)
        self.assertEqual(len(await self._all(TrafficPoint10s, "requests")), 2)


class TestRollup(_DB):
    async def test_two_nodes_fold_once(self):
        rows = []
        for node in range(2):  # the same buckets, written by two nodes
            for i in range(12):  # two minutes of 10-second buckets
                v = float(i + node)
                rows.append(
                    dict(
                        series="latency_ms",
                        labels="group=user",
                        bucket_start=T0 + timedelta(seconds=10 * i),
                        count=2,
                        sum=2 * v,
                        min=v,
                        max=v + 1,
                    )
                )
        await self._add(TrafficPoint10s, rows)

        now = T0 + timedelta(minutes=2, seconds=30)
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            self.assertEqual(await traffic.rollup(s, "10s", "1m", now=now), 2)
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            self.assertEqual(
                await traffic.rollup(s, "10s", "1m", now=now), 0, "watermark"
            )

        minutes = sorted(await self._all(TrafficPoint1m), key=lambda r: r.bucket_start)
        self.assertEqual(
            [traffic._aware(m.bucket_start) for m in minutes],
            [T0, T0 + timedelta(minutes=1)],
        )
        first = minutes[0]
        self.assertEqual(first.count, 2 * 2 * 6)
        self.assertEqual(first.min, 0.0)
        self.assertEqual(first.max, 7.0)  # i=5, node 1: v=6, max v+1
        self.assertAlmostEqual(
            first.sum, sum(2 * (i + n) for n in range(2) for i in range(6))
        )

    async def test_minutes_fold_into_hours(self):
        await self._add(
            TrafficPoint1m,
            [
                dict(
                    series="requests",
                    labels="",
                    bucket_start=T0 + timedelta(minutes=m),
                    count=1,
                    sum=1.0,
                    min=1.0,
                    max=1.0,
                )
                for m in range(60)
            ],
        )
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            n = await traffic.rollup(
                s,
                "1m",
                "1h",
                now=T0 + timedelta(hours=1, minutes=5),
                margin=timedelta(minutes=2),
            )
        self.assertEqual(n, 1)
        hours = await self._all(TrafficPoint1h)
        self.assertEqual((hours[0].count, hours[0].sum), (60, 60.0))

    async def test_sessions_active(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            count = await traffic.sample_active_sessions(s)
        rows = await self._all(TrafficPoint10s, "sessions.active")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].max, float(count))

    async def test_job_flushes_a_write_through_writer(self):
        # On SQLite the request log flushes only after a request; the rollup
        # job flushes it too, so an idle node writes its gauge samples.
        from txwtf.core import request_log
        from txwtf.core.jobs import TrafficRollupJobManager

        counters = traffic.TrafficCounters(self.engine, node="idle")
        counters.ws_opened()
        writer = request_log.RequestLogWriter(self.engine, flush_seconds=0)
        writer.traffic = counters
        previous = request_log.get_request_log_writer()
        request_log.set_request_log_writer(writer)
        try:
            await TrafficRollupJobManager(self.engine)._execute_job()
        finally:
            request_log.set_request_log_writer(previous)
        rows = [
            r
            for r in await self._all(TrafficPoint10s, "connections.live")
            if "node=idle" in r.labels
        ]
        self.assertEqual([(r.count, r.max) for r in rows], [(1, 1.0)])

    async def test_job_purges_old_points(self):
        from txwtf.core.jobs import TrafficRollupJobManager

        old = datetime.now(timezone.utc) - timedelta(days=3)
        recent = datetime.now(timezone.utc) - timedelta(hours=1)
        await self._add(
            TrafficPoint10s,
            [
                dict(series="requests", bucket_start=old, count=1, sum=1.0),
                dict(series="requests", bucket_start=recent, count=1, sum=1.0),
            ],
        )
        job = TrafficRollupJobManager(self.engine)
        result = await job._execute_job()
        self.assertEqual(result["purged"]["traffic_10s"], 1)
        self.assertEqual(await job._purge(), {}, "once an hour")
        rows = await self._all(TrafficPoint10s, "requests")
        self.assertEqual(len(rows), 1)


class TestRead(_DB):
    async def test_sum_filter_and_group(self):
        await self._add(
            TrafficPoint10s,
            [
                dict(
                    series="requests",
                    labels="group=user,status_class=2xx",
                    bucket_start=T0,
                    count=3,
                    sum=3.0,
                    min=1.0,
                    max=1.0,
                ),
                dict(
                    series="requests",
                    labels="group=user,status_class=2xx",
                    bucket_start=T0,
                    count=2,
                    sum=2.0,
                    min=1.0,
                    max=1.0,
                ),
                dict(
                    series="requests",
                    labels="group=user,status_class=4xx",
                    bucket_start=T0,
                    count=1,
                    sum=1.0,
                    min=1.0,
                    max=1.0,
                ),
                dict(
                    series="requests",
                    labels="group=social,status_class=2xx",
                    bucket_start=T0,
                    count=4,
                    sum=4.0,
                    min=1.0,
                    max=1.0,
                ),
            ],
        )
        end = T0 + timedelta(minutes=1)
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            total = await traffic.read_series(s, "requests", T0, end)
            user = await traffic.read_series(
                s, "requests", T0, end, labels={"group": "user"}
            )
            by_status = await traffic.read_series(
                s, "requests", T0, end, group_by=["status_class"]
            )
        self.assertEqual([p["count"] for p in total], [10])
        self.assertEqual([p["count"] for p in user], [6])
        self.assertEqual(
            {p["labels"]["status_class"]: p["count"] for p in by_status},
            {"2xx": 9, "4xx": 1},
        )

    def test_pick_tier(self):
        self.assertEqual(traffic.pick_tier(T0, T0 + timedelta(hours=1)), "10s")
        self.assertEqual(traffic.pick_tier(T0, T0 + timedelta(days=1)), "1m")
        self.assertEqual(traffic.pick_tier(T0, T0 + timedelta(days=30)), "1h")


class TestEndToEnd(_DB):
    def _client(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._lifespan.app),
            base_url="http://test",
        )

    async def test_requests_reach_the_series(self):
        async with self._client() as ac:
            await ac.post(
                "/user/login", json={"username": "nobody-here", "password": "x"}
            )
            await ac.get("/user/info")
        await self._app._request_log_writer.flush(final=True)
        rows = await self._all(TrafficPoint10s)
        series = {r.series for r in rows}
        self.assertTrue(
            {
                "requests",
                "latency_ms",
                "bytes.in",
                "bytes.out",
                "requests.geo",
                "logins",
            }
            <= series
        )
        logins = [r for r in rows if r.series == "logins"]
        self.assertEqual(logins[0].labels, "method=password,result=fail")
        groups = {
            traffic.parse_labels(r.labels).get("group")
            for r in rows
            if r.series == "requests"
        }
        self.assertEqual(groups, {"user"})


class TestEndToEndRateLimit(TestEndToEnd):
    async def asyncSetUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        rl.configure_policies(
            {"auth_strict": RatePolicy("auth_strict", limit=1, window_seconds=60)}
        )
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        rl.reset_policies()
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    async def test_requests_reach_the_series(self):
        async with self._client() as ac:
            for _ in range(3):
                await ac.post(
                    "/user/login", json={"username": "nobody", "password": "x"}
                )
        await self._app._request_log_writer.flush(final=True)
        refusals = await self._all(TrafficPoint10s, "refusals")
        reasons = {r.labels: r.count for r in refusals}
        self.assertGreaterEqual(reasons.get("reason=rate_limit", 0), 1)


if __name__ == "__main__":
    unittest.main()
