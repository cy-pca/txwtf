"""
Tests for ``response_mode`` (OAuth 2.0 Form Post Response Mode / Multiple
Response Type Encoding Practices).

The authorization-code flow defaults to ``query``, which is what every response
did before this existed. ``fragment`` and ``form_post`` both exist to keep the
authorization code out of places it would otherwise be recorded -- server
access logs, Referer headers, browser history -- so the interesting part is not
that they work, but that they are applied *consistently*: an RP that asked for
form_post and got a 302 on the error branch would have the parameters leak into
the URL it was specifically trying to avoid.
"""

import unittest
from urllib.parse import parse_qs, urlsplit

from txwtf.api.oidc import (
    RESPONSE_MODES_SUPPORTED,
    _authz_response,
    _form_post_html,
    _redirect_with_fragment,
)
from txwtf.core.oidc import openid_configuration

_RP = "https://rp.example/callback"


class TestResponseModeDispatch(unittest.TestCase):
    def test_default_and_query_both_use_the_query_string(self):
        """No response_mode must behave exactly as before this feature."""
        for mode in (None, "", "query"):
            with self.subTest(mode=mode):
                resp = _authz_response(_RP, {"code": "abc", "state": "s1"}, mode)
                self.assertEqual(resp.status_code, 302)
                q = parse_qs(urlsplit(resp.headers["location"]).query)
                self.assertEqual(q["code"], ["abc"])
                self.assertEqual(q["state"], ["s1"])

    def test_fragment_mode_puts_params_after_the_hash(self):
        resp = _authz_response(_RP, {"code": "abc", "state": "s1"}, "fragment")
        self.assertEqual(resp.status_code, 302)
        parts = urlsplit(resp.headers["location"])

        self.assertEqual(parts.query, "", "code must not also be in the query")
        frag = parse_qs(parts.fragment)
        self.assertEqual(frag["code"], ["abc"])
        self.assertEqual(frag["state"], ["s1"])

    def test_form_post_returns_a_self_submitting_form_not_a_redirect(self):
        resp = _authz_response(_RP, {"code": "abc", "state": "s1"}, "form_post")
        self.assertEqual(resp.status_code, 200)

        body = resp.body.decode()
        self.assertIn('method="post"', body)
        self.assertIn(f'action="{_RP}"', body)
        self.assertIn('name="code" value="abc"', body)
        self.assertIn('name="state" value="s1"', body)

    def test_form_post_is_not_cached(self):
        """The document carries an authorization code, so it must not be stored."""
        resp = _authz_response(_RP, {"code": "abc"}, "form_post")
        self.assertEqual(resp.headers["cache-control"], "no-store")

    def test_none_valued_params_are_omitted_in_every_mode(self):
        """A missing state must not become the literal string "None"."""
        for mode in ("query", "fragment", "form_post"):
            with self.subTest(mode=mode):
                resp = _authz_response(_RP, {"code": "abc", "state": None}, mode)
                blob = (
                    resp.body.decode()
                    if mode == "form_post"
                    else resp.headers["location"]
                )
                self.assertNotIn("None", blob)
                self.assertNotIn("state", blob)


class TestFormPostEscaping(unittest.TestCase):
    """form_post is the one mode that puts RP-supplied values into a document.

    ``state`` is copied verbatim from the RP's request, so without escaping this
    response would be an XSS sink in the provider's own origin.
    """

    def test_state_cannot_break_out_of_the_value_attribute(self):
        hostile = '"><script>alert(1)</script>'
        body = _form_post_html(_RP, {"code": "abc", "state": hostile})

        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("&quot;&gt;", body)

    def test_redirect_uri_is_escaped_in_the_form_action(self):
        body = _form_post_html('https://rp.example/cb"><script>x</script>', {})
        self.assertNotIn("<script>", body)

    def test_parameter_names_are_escaped_too(self):
        body = _form_post_html(_RP, {'evil"><script>y</script>': "v"})
        self.assertNotIn("<script>", body)


class TestFragmentPreservesExistingUrlParts(unittest.TestCase):
    def test_existing_query_string_survives(self):
        """A registered redirect_uri may legitimately carry its own query."""
        url = _redirect_with_fragment(
            "https://rp.example/cb?tenant=acme", {"code": "abc"}
        )
        parts = urlsplit(url)
        self.assertEqual(parse_qs(parts.query)["tenant"], ["acme"])
        self.assertEqual(parse_qs(parts.fragment)["code"], ["abc"])


class TestDiscoveryAdvertisesTheModes(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_matches_what_the_endpoint_accepts(self):
        """A mode promised in metadata that the endpoint rejects is worse than
        one that is simply absent, so the two lists must agree."""
        from unittest.mock import patch

        from txwtf.core import oidc as core_oidc

        with patch.object(core_oidc, "get_local_domain", return_value="tx.wtf"):
            doc = await openid_configuration(session=None)

        self.assertEqual(
            sorted(doc["response_modes_supported"]),
            sorted(RESPONSE_MODES_SUPPORTED),
        )


if __name__ == "__main__":
    unittest.main()
