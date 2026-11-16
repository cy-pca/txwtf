"""
Tests for how the OIDC issuer is configured.

The issuer is derived from the deployment's home domain, which silently
defaults to "localhost". That is how production ended up advertising

    "issuer": "https://localhost"

with every endpoint under https://localhost -- a provider that responds to
discovery and serves a real JWKS, yet cannot be used by any relying party, and
would mint ID tokens carrying the wrong ``iss``. Nothing failed; it just did
the wrong thing quietly.

These pin the two halves of the fix: the issuer really does follow the
configured domain, and the default really is the value the startup warning
looks for.
"""

import os
import unittest
from unittest.mock import patch

from txwtf.core.defaults import FEDERATION_LOCAL_DOMAIN


class TestOIDCIssuerConfig(unittest.IsolatedAsyncioTestCase):
    async def test_issuer_follows_the_configured_domain(self):
        """A configured domain must appear verbatim in the issuer."""
        from txwtf.core import oidc

        with patch.object(oidc, "get_local_domain", return_value="tx.wtf"):
            issuer = await oidc.oidc_issuer(session=None)

        self.assertEqual(issuer, "https://tx.wtf")

    async def test_issuer_is_https_even_for_a_bare_domain(self):
        """The scheme is not negotiable: OIDC issuers must be https.

        A provider served over plain http advertises endpoints no relying
        party will accept, so this is asserted rather than assumed.
        """
        from txwtf.core import oidc

        with patch.object(oidc, "get_local_domain", return_value="example.test"):
            issuer = await oidc.oidc_issuer(session=None)

        self.assertTrue(issuer.startswith("https://"), issuer)

    async def test_discovery_endpoints_all_hang_off_the_issuer(self):
        """Every advertised endpoint must share the issuer's origin.

        The production symptom was not one bad field -- authorization_endpoint,
        token_endpoint, jwks_uri and the rest were all under
        https://localhost, because they are all built from the issuer.
        """
        from txwtf.core import oidc

        with patch.object(oidc, "get_local_domain", return_value="tx.wtf"):
            doc = await oidc.openid_configuration(session=None)

        self.assertEqual(doc["issuer"], "https://tx.wtf")
        for key, value in doc.items():
            if key.endswith(("_endpoint", "_uri")):
                self.assertTrue(
                    value.startswith("https://tx.wtf/"),
                    f"{key} does not hang off the issuer: {value}",
                )

    def test_the_default_domain_is_what_the_startup_warning_checks(self):
        """The warning compares against this constant; keep them in step.

        If the default ever changes without the check changing with it, the
        warning goes quiet and this misconfiguration becomes silent again --
        which is the whole failure mode being guarded here.
        """
        self.assertEqual(FEDERATION_LOCAL_DOMAIN, "localhost")

    async def test_env_var_supplies_the_domain_when_the_setting_is_unset(self):
        """TXWTF_LOCAL_DOMAIN is the deployment-level knob.

        Resolution order is the federation.local_domain setting, then this
        variable, then the default. Production had neither, which is why the
        compose file now sets it.
        """
        from txwtf.core import federation

        with patch.object(federation, "_fed_get", return_value=None):
            with patch.dict(os.environ, {"TXWTF_LOCAL_DOMAIN": "tx.wtf"}):
                domain = await federation.get_local_domain(session=None)

        self.assertEqual(domain, "tx.wtf")


if __name__ == "__main__":
    unittest.main()
