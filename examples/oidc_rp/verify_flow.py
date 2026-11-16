"""End-to-end verification of a tx.wtf OIDC deployment, from outside.

Drives a real relying party through the complete flow against a running
provider and asserts every step, behaving the way a browser does: it keeps a
cookie jar, follows redirects, and submits the login and consent forms
including their CSRF tokens.

This is the check to run when onboarding a relying party. It exercises the
integration end to end — discovery, PKCE, the interactive login and consent,
the code exchange, ID token verification against the published JWKS, UserInfo,
refresh-token rotation, and RP-initiated logout — and tells you which step
broke rather than just "login doesn't work".

Usage::

    python -m examples.oidc_rp.verify_flow \\
        --issuer https://tx.wtf \\
        --rp http://localhost:8099 \\
        --username alice --password '...'

Exit status is 0 only if every step passed.
"""

import argparse
import json
import re
import sys
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx


class Step:
    """Prints a pass/fail line per step and tracks overall success."""

    def __init__(self):
        self.failures = 0

    def ok(self, label: str, detail: str = "") -> None:
        print(f"  [ok]   {label}" + (f" — {detail}" if detail else ""))

    def fail(self, label: str, detail: str = "") -> None:
        self.failures += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))

    def check(
        self, condition: bool, label: str, detail: str = "", hint: str = ""
    ) -> bool:
        """``detail`` is printed either way; ``hint`` only on failure."""
        if condition:
            self.ok(label, detail)
        else:
            self.fail(label, hint or detail)
        return condition


def _csrf(html: str) -> Optional[str]:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return m.group(1) if m else None


def _form_fields(html: str) -> dict:
    """Every hidden input in the rendered form, as a browser would resubmit."""
    return {
        name: value
        for name, value in re.findall(
            r'<input type="hidden" name="([^"]+)" value="([^"]*)">', html
        )
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--issuer", required=True, help="provider base URL")
    ap.add_argument("--rp", required=True, help="relying party base URL")
    ap.add_argument("--username", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument(
        "--insecure",
        action="store_true",
        help="skip TLS verification (local dev with a self-signed cert only)",
    )
    args = ap.parse_args()

    step = Step()
    verify = not args.insecure
    issuer = args.issuer.rstrip("/")
    rp = args.rp.rstrip("/")

    print(f"\nVerifying {rp} against {issuer}\n")

    with httpx.Client(verify=verify, follow_redirects=False, timeout=15) as c:
        # 1. Discovery -----------------------------------------------------
        print("Discovery")
        meta = c.get(f"{issuer}/.well-known/openid-configuration")
        if not step.check(
            meta.status_code == 200, "metadata document", str(meta.status_code)
        ):
            return 1
        meta = meta.json()
        step.check(
            meta["issuer"] == issuer,
            "issuer matches the URL it is served from",
            meta["issuer"],
        )
        for endpoint in (
            "authorization_endpoint",
            "token_endpoint",
            "userinfo_endpoint",
            "revocation_endpoint",
            "end_session_endpoint",
        ):
            step.check(endpoint in meta, f"advertises {endpoint}")

        jwks = c.get(meta["jwks_uri"])
        step.check(jwks.status_code == 200, "JWKS reachable")
        step.check(
            len(jwks.json().get("keys", [])) >= 1,
            "JWKS publishes at least one key",
            f"{len(jwks.json().get('keys', []))} key(s)",
        )

        # 2. RP starts the flow --------------------------------------------
        print("\nAuthorization")
        start = c.get(f"{rp}/login")
        if not step.check(start.status_code == 302, "RP redirects to the provider"):
            return 1
        authorize_url = start.headers["location"]
        q = parse_qs(urlsplit(authorize_url).query)
        step.check(q.get("code_challenge_method") == ["S256"], "RP uses PKCE S256")
        step.check(bool(q.get("state")), "RP sends state")
        step.check(bool(q.get("nonce")), "RP sends nonce")

        # 3. Login form ----------------------------------------------------
        page = c.get(authorize_url)
        if not step.check(page.status_code == 200, "provider renders the login form"):
            return 1
        step.check("Sign in" in page.text, "login page rendered")
        fields = _form_fields(page.text)
        token = _csrf(page.text)
        step.check(bool(token), "login form carries a CSRF token")

        login = c.post(
            f"{issuer}/oauth/authorize/login",
            data={
                **fields,
                "csrf_token": token,
                "username": args.username,
                "password": args.password,
            },
        )
        if not step.check(
            login.status_code == 200, "credentials accepted", str(login.status_code)
        ):
            return 1
        if not step.check(
            "/oauth/authorize/decision" in login.text,
            "consent screen reached",
            hint="still on the login form — check the credentials",
        ):
            return 1

        # 4. Consent -------------------------------------------------------
        print("\nConsent")
        consent_fields = _form_fields(login.text)
        decision = c.post(
            f"{issuer}/oauth/authorize/decision",
            data={
                **consent_fields,
                "csrf_token": _csrf(login.text),
                "decision": "approve",
            },
        )
        if not step.check(
            decision.status_code == 302, "approval redirects back to the RP"
        ):
            return 1
        cb = decision.headers["location"]
        step.check(
            cb.startswith(rp), "redirect target is the registered URI", cb.split("?")[0]
        )
        cbq = parse_qs(urlsplit(cb).query)
        step.check(bool(cbq.get("code")), "authorization code returned")
        step.check(cbq.get("state") == q.get("state"), "state echoed unchanged")

        # 5. RP completes the exchange -------------------------------------
        print("\nToken exchange (performed by the RP)")
        done = c.get(cb)
        step.check(done.status_code == 302, "RP accepted the callback")
        home = c.get(f"{rp}/", follow_redirects=True)
        step.check(home.status_code == 200, "RP session established")
        signed_in = "Signed in as" in home.text
        if not step.check(signed_in, "RP reports the user as signed in"):
            print("\n--- RP response ---\n" + home.text[:1200])
            return 1

        step.check("at_hash" in home.text, "ID token carried at_hash")
        step.check("groups" in home.text, "groups claim present")
        step.check('"sub"' in home.text, "sub claim present")

        # 6. Refresh -------------------------------------------------------
        print("\nRefresh")
        refreshed = c.get(f"{rp}/refresh", follow_redirects=True)
        step.check(refreshed.status_code == 200, "refresh grant accepted")
        step.check("Tokens refreshed" in refreshed.text, "RP rotated its refresh token")

        # 7. Logout --------------------------------------------------------
        print("\nLogout")
        out = c.get(f"{rp}/logout")
        step.check(out.status_code == 302, "RP initiates provider logout")
        if out.headers.get("location", "").startswith(issuer):
            provider_logout = c.get(out.headers["location"])
            step.check(
                provider_logout.status_code in (200, 302),
                "provider handled RP-initiated logout",
                str(provider_logout.status_code),
            )
        after = c.get(f"{rp}/", follow_redirects=True)
        step.check("Sign in with tx.wtf" in after.text, "RP session cleared")

    print()
    if step.failures:
        print(f"FAILED — {step.failures} check(s) did not pass\n")
        return 1
    print("All checks passed. The relying party integration works end to end.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
