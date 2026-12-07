"""
Tests for the rest of TA2/TA3/TA7 (docs/roadmap/TRAFFIC_ANALYTICS.md):

- latency histograms, through flush, rollup and reads, give p50/p95/p99;
- ``requests.geo`` has a region label, ``clients`` a family, and requests a
  ``tls`` label (X-Forwarded-Proto only from a trusted proxy);
- a login the country policy refused counts as a ``country`` refusal;
- federation activities and live peers are counted;
- the request log from before the series began is folded in once;
- public stats list regions under the distinct-clients rule.

Clocks are fixed: the CI runner is slow enough that wall-clock windows move.
"""

import unittest
from datetime import datetime, timedelta, timezone

from sqlmodel import select

from tests.test_public_stats import _PublicCase
from tests.test_traffic import _DB, _Counters
from tests.test_traffic_api import _point
from txwtf.api import RequestLoggingMiddleware
from txwtf.core import country_policy as cp
from txwtf.core import propagation, traffic
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    RequestLog,
    TrafficPoint1h,
    TrafficPoint1m,
    TrafficPoint10s,
)

T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)


class TestHistograms(unittest.TestCase):
    def test_quantile_interpolates_in_the_bucket(self):
        edges = traffic.HISTOGRAMS["latency_ms"]
        hist = [0] * (len(edges) + 1)
        hist[4] = 100  # all in (50, 100]
        self.assertAlmostEqual(traffic.quantile(hist, edges, 0.5), 75.0)
        self.assertAlmostEqual(traffic.quantile(hist, edges, 0.99), 99.5)
        # the overflow bucket ends at the observed peak
        over = [0] * (len(edges) + 1)
        over[-1] = 10
        self.assertAlmostEqual(traffic.quantile(over, edges, 0.5, peak=30000), 20000)
        self.assertIsNone(traffic.quantile([0, 0], edges, 0.5))

    def test_counters_keep_a_histogram(self):
        c = _Counters()
        for ms in (3, 7, 40, 40, 900):
            c.observe("latency_ms", {"group": "user"}, ms)
        agg = c._buckets[(T0, "latency_ms", "group=user")]
        self.assertEqual(sum(agg.hist), 5)
        self.assertEqual(agg.hist[0], 1)  # <= 5
        self.assertEqual(agg.hist[1], 1)  # <= 10
        self.assertEqual(agg.hist[3], 2)  # <= 50
        self.assertEqual(agg.hist[7], 1)  # <= 1000
        self.assertIsNone(c._buckets.get((T0, "requests", "")), "only latency")


class TestHistogramStorage(_DB):
    async def test_flush_rollup_and_read(self):
        c = _Counters(self.engine)
        for i in range(100):
            c.observe("latency_ms", {"group": "user"}, float(i + 1), when=T0)
        c.now = T0 + timedelta(seconds=15)
        await c.flush()
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await traffic.rollup(s, "10s", "1m", now=T0 + timedelta(minutes=2))
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            minute = await traffic.read_series(
                s, "latency_ms", T0, T0 + timedelta(minutes=1), tier="1m"
            )
        self.assertEqual(len(minute), 1)
        p = minute[0]
        self.assertEqual(sum(p["hist"]), 100)
        self.assertTrue(50 <= p["p50"] <= 100, p["p50"])
        self.assertTrue(p["p50"] <= p["p95"] <= p["p99"] <= 100)


class TestLabels(unittest.TestCase):
    def test_client_family(self):
        cases = {
            "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0": "browser",
            "Mozilla/5.0 (compatible; Googlebot/2.1)": "bot",
            "Mozilla/5.0 (compatible; LinkPreviewBot/1.0)": "bot",
            "curl/8.5.0": "bot",
            "cvc-net/1": "nicotina",
            "cvc-ari": "nicotina",
            "txwtf-client/0.7.0": "sdk",
            "python-httpx/0.28.1": "sdk",
            "": "other",
            None: "other",
            "SomethingElse/1": "other",
        }
        for ua, family in cases.items():
            self.assertEqual(traffic.client_family(ua), family, ua)

    def test_region_clients_and_tls(self):
        c = _Counters()
        c.observe_request(
            {
                "endpoint": "/social/posts",
                "method": "GET",
                "status_code": 200,
                "geo_country_code": "US",
                "user_agent": "cvc-net/1",
            },
            region="US-TX",
            tls=True,
        )
        keys = {(s, l) for (_, s, l) in c._buckets}
        self.assertIn(("requests.geo", "country=US,region=US-TX"), keys)
        self.assertIn(("clients", "family=nicotina"), keys)
        self.assertIn(
            ("requests", "group=social,method=GET,status_class=2xx,tls=yes"), keys
        )

    def test_oauth_logins_succeed_with_a_redirect(self):
        c = _Counters()
        c.observe_request(
            {"endpoint": "/oauth/authorize/login", "method": "POST", "status_code": 303}
        )
        c.observe_request(
            {"endpoint": "/oauth/device", "method": "POST", "status_code": 400}
        )
        keys = {(s, l) for (_, s, l) in c._buckets}
        self.assertIn(("logins", "method=password,result=ok"), keys)
        self.assertIn(("logins", "method=device,result=fail"), keys)


class _Writer:
    def __init__(self):
        self.rows = []

    def record(self, **fields):
        self.rows.append(fields)


def _scope(peer="203.0.113.9", headers=(), **extra):
    return {
        "type": "http",
        "path": "/user/login",
        "client": (peer, 1234),
        "scheme": "http",
        "headers": [(k.encode(), v.encode()) for k, v in headers],
        **extra,
    }


class TestMiddlewareLabels(unittest.TestCase):
    def setUp(self):
        self.writer = _Writer()
        self.mw = RequestLoggingMiddleware(None, engine=None, writer=self.writer)

    def test_tls_from_a_trusted_proxy_only(self):
        forwarded = [("x-forwarded-proto", "https")]
        self.assertTrue(self.mw._tls(_scope(peer="127.0.0.1", headers=forwarded)))
        self.assertFalse(self.mw._tls(_scope(peer="203.0.113.9", headers=forwarded)))
        self.assertTrue(self.mw._tls(_scope(scheme="https")))
        self.assertFalse(self.mw._tls(_scope(peer="127.0.0.1")))

    def test_country_refused_login(self):
        scope = _scope(**{cp.SCOPE_REFUSED: "KP"})
        self.mw._record(scope, method="POST", status_code=403)
        self.assertEqual(self.writer.rows[-1]["_refusal"], "country")
        # an exempt account's login isn't a refusal
        scope = _scope(**{cp.SCOPE_REFUSED: "KP", cp.SCOPE_EXEMPT: True})
        self.mw._record(scope, method="POST", status_code=200)
        self.assertNotIn("_refusal", self.writer.rows[-1])


class TestFederation(_DB):
    async def test_inbound_and_outbound_are_counted(self):
        c = _Counters()
        traffic.set_traffic_counters(c)
        self.addCleanup(traffic.set_traffic_counters, None)
        with self.assertRaises(FederationError):
            await propagation.process_inbound(None, {}, local_domain="here.test")
        traffic.observe_federation("out", "delivered", "peer.test")
        keys = {(s, l) for (_, s, l) in c._buckets}
        self.assertIn(
            ("federation.activities", "direction=in,peer=unknown,result=refused"), keys
        )
        self.assertIn(
            ("federation.activities", "direction=out,peer=peer.test,result=delivered"),
            keys,
        )

    async def test_live_peers_sampled(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            count = await traffic.sample_federation_peers(s, now=T0)
        rows = await self._all(TrafficPoint10s, "federation.peers.live")
        self.assertEqual([(r.max, r.count) for r in rows], [(float(count), 1)])


class TestBackfill(_DB):
    async def test_folds_history_once(self):
        first = T0 + timedelta(minutes=20)  # the series begin here
        h0 = traffic.floor_time(first, 3600)
        old = h0 - timedelta(hours=5, minutes=17)
        seam = first - timedelta(minutes=7)  # in first's hour, before it
        rows = [
            RequestLog(
                timestamp=old + timedelta(seconds=i),
                endpoint="/user/x",
                method="GET",
                status_code=200,
                response_time_ms=20.0,
            )
            for i in range(6)
        ] + [
            RequestLog(
                timestamp=seam,
                endpoint="/user/x",
                method="GET",
                status_code=500,
                response_time_ms=40.0,
            ),
            # after the series began: already counted, left alone
            RequestLog(
                timestamp=first + timedelta(seconds=30),
                endpoint="/user/x",
                method="GET",
                status_code=200,
            ),
        ]
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            s.add_all(rows)
            s.add(_point(TrafficPoint10s, "requests", "group=user", first, 1))
            await s.commit()

        now = first + timedelta(days=1)
        results = []
        for _ in range(5):
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                results.append(
                    await traffic.backfill_from_request_logs(
                        s, now=now, limit=4, groups={"user"}
                    )
                )
            if results[-1]["done"]:
                break
        self.assertEqual(sum(r["rows"] for r in results), 7)
        self.assertTrue(results[-1]["done"])
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            again = await traffic.backfill_from_request_logs(s, now=now)
        self.assertEqual(again, {"rows": 0, "done": True})

        hours = await self._all(TrafficPoint1h, "requests")
        self.assertEqual(sum(r.count for r in hours), 6, "the seam isn't in hours")
        minutes = await self._all(TrafficPoint1m, "requests")
        self.assertEqual(sum(r.count for r in minutes), 7)

        # The rollup folds the seam (and the series' own minutes) into H0's
        # hour; the old minutes stay out of it.
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await traffic.rollup(s, "10s", "1m", now=first + timedelta(hours=2))
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await traffic.rollup(
                s,
                "1m",
                "1h",
                now=first + timedelta(hours=2),
                margin=timedelta(minutes=2),
            )
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            points = await traffic.read_series(
                s, "requests", old - timedelta(hours=1), now, tier="1h"
            )
            latency = await traffic.read_series(
                s, "latency_ms", old - timedelta(hours=1), now, tier="1h"
            )
        self.assertEqual(sum(p["count"] for p in points), 8)  # 6 + seam + 1 point
        self.assertEqual(sum(sum(p["hist"] or []) for p in latency), 7)


class TestPublicRegions(_PublicCase):
    async def test_regions_need_their_own_clients(self):
        when = traffic.floor_time(self.NOW - timedelta(minutes=2), 10)
        await self._add(
            [
                _point(
                    TrafficPoint10s, "requests.geo", "country=US,region=US-TX", when, 60
                ),
                _point(
                    TrafficPoint10s, "requests.geo", "country=US,region=US-CA", when, 30
                ),
                _point(TrafficPoint10s, "requests.geo", "country=US", when, 10),
            ]
        )
        for i in range(12):
            self.clients.observe("US", f"10.1.0.{i}", self.NOW, region="US-TX")
        for i in range(3):
            self.clients.observe("US", f"10.2.0.{i}", self.NOW, region="US-CA")
        day = (await self._compute())["countries"]["day"]
        self.assertEqual(
            [(r["region"], r["country"], r["requests"]) for r in day["regions"]],
            [("US-TX", "US", 60)],
        )
        self.assertAlmostEqual(day["regions"][0]["share"], 0.6)
        self.assertEqual([c["country"] for c in day["countries"]], ["US"])


if __name__ == "__main__":
    unittest.main()
