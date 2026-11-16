"""
Tests for FrontendNoCacheMiddleware.

This used to be an ``@app.middleware("http")`` function, which FastAPI wraps in
starlette's ``BaseHTTPMiddleware``. That runs the downstream app inside an anyio
task group plumbed over memory streams, with two consequences that mattered:
any downstream exception surfaced as ``BaseExceptionGroup: unhandled errors in
a TaskGroup`` with the real cause buried under stream-plumbing frames, and the
wrapper is itself fragile under concurrency. Because it was the outermost user
middleware, every request in the API paid for both -- which is the shape the
flaky federation failures took.

It is now raw ASGI, like the rest of the middleware in this package. These
tests pin the behaviour so the decorator form does not creep back in.
"""

import unittest

from txwtf.api import FrontendNoCacheMiddleware

_NO_CACHE = b"no-cache, must-revalidate"


async def _drive(paths_app, path, scope_type="http"):
    """Run the middleware over a fake ASGI app and return the sent messages."""
    sent = []

    async def receive():  # pragma: no cover - never used by these paths
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    mw = FrontendNoCacheMiddleware(paths_app)
    await mw({"type": scope_type, "path": path}, receive, send)
    return sent


def _headers_of(sent):
    for m in sent:
        if m["type"] == "http.response.start":
            return {k.lower(): v for k, v in m.get("headers", [])}
    return {}


async def _plain_app(scope, receive, send):
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/html")],
        }
    )
    await send({"type": "http.response.body", "body": b"hi"})


class TestFrontendNoCacheMiddleware(unittest.IsolatedAsyncioTestCase):
    async def test_marks_frontend_paths_no_cache(self):
        """The paths that serve the SPA must always revalidate."""
        for path in (
            "/",
            "/app",
            "/app/profile",
            "/static/js/app.js",
            "/static/css/x.css",
        ):
            with self.subTest(path=path):
                headers = _headers_of(await _drive(_plain_app, path))
                self.assertEqual(headers.get(b"cache-control"), _NO_CACHE)

    async def test_leaves_other_paths_alone(self):
        """API responses keep whatever caching they chose."""
        for path in ("/health", "/healthz", "/user/login", "/static/img/logo.png"):
            with self.subTest(path=path):
                headers = _headers_of(await _drive(_plain_app, path))
                self.assertNotIn(b"cache-control", headers)

    async def test_replaces_rather_than_duplicates_cache_control(self):
        """A downstream Cache-Control must not survive alongside ours.

        Two cache-control headers is not a merge, it is ambiguity, and which
        one a browser honours is not worth relying on.
        """

        async def app_with_cache_header(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"cache-control", b"max-age=31536000")],
                }
            )
            await send({"type": "http.response.body", "body": b""})

        sent = await _drive(app_with_cache_header, "/app")
        start = next(m for m in sent if m["type"] == "http.response.start")
        cache_headers = [
            v for k, v in start["headers"] if k.lower() == b"cache-control"
        ]
        self.assertEqual(cache_headers, [_NO_CACHE])

    async def test_passes_non_http_scopes_straight_through(self):
        """WebSocket and lifespan traffic must not be touched."""
        seen = {}

        async def ws_app(scope, receive, send):
            seen["type"] = scope["type"]
            await send({"type": "websocket.accept"})

        sent = await _drive(ws_app, "/ws/user", scope_type="websocket")
        self.assertEqual(seen["type"], "websocket")
        self.assertEqual(sent[0]["type"], "websocket.accept")

    async def test_downstream_errors_propagate_unwrapped(self):
        """A downstream error must arrive as itself, not an ExceptionGroup.

        This is the regression that matters most. Under BaseHTTPMiddleware the
        real exception was wrapped in a task-group ExceptionGroup, which is why
        the flaky federation failures were so hard to read.
        """

        class Boom(RuntimeError):
            pass

        async def exploding_app(scope, receive, send):
            raise Boom("downstream blew up")

        with self.assertRaises(Boom):
            await _drive(exploding_app, "/app")


if __name__ == "__main__":
    unittest.main()
