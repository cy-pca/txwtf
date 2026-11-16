"""A real OpenID Connect relying party for tx.wtf.

This is a complete, runnable RP — not a test double. Point it at a tx.wtf
deployment, click "Sign in", and it performs the whole Authorization Code +
PKCE flow against the live provider: discovery, authorization redirect, code
exchange, ID token verification against the published JWKS, a UserInfo call,
a refresh, and RP-initiated logout.

It exists for two reasons:

1. To close the last item on the OIDC roadmap — proving the provider works
   for an *external* application over real HTTP, rather than only for the
   in-process test harness.
2. As the reference an operator copies when onboarding a real relying party
   such as ``pkg.tx.wtf``. Everything an RP has to get right is here and
   commented, including the parts that are easy to skip and dangerous to skip.

Run it::

    txwtf register-oidc-client --name "Reference RP" \\
        --redirect-uri http://localhost:8099/callback \\
        --scopes "openid profile email groups offline_access"

    export TXWTF_RP_ISSUER=http://localhost:8086
    export TXWTF_RP_CLIENT_ID=...
    export TXWTF_RP_CLIENT_SECRET=...
    python -m uvicorn examples.oidc_rp.app:app --port 8099

Then open http://localhost:8099.
"""

import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

ISSUER = os.environ.get("TXWTF_RP_ISSUER", "http://localhost:8086").rstrip("/")
CLIENT_ID = os.environ.get("TXWTF_RP_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("TXWTF_RP_CLIENT_SECRET") or None
BASE_URL = os.environ.get("TXWTF_RP_BASE_URL", "http://localhost:8099").rstrip("/")
REDIRECT_URI = f"{BASE_URL}/callback"
SCOPE = os.environ.get("TXWTF_RP_SCOPE", "openid profile email groups offline_access")
# Set TXWTF_RP_INSECURE_TLS=1 only against a local dev provider using a
# self-signed certificate. Never in production: skipping verification means an
# on-path attacker can impersonate the identity provider outright.
VERIFY_TLS = os.environ.get("TXWTF_RP_INSECURE_TLS", "0") != "1"

app = FastAPI(title="tx.wtf OIDC reference RP")

# Server-side state, keyed by an opaque cookie. A real RP would use its own
# session store; the shape is what matters.
_SESSIONS: Dict[str, Dict[str, Any]] = {}
_PENDING: Dict[str, Dict[str, str]] = {}

_metadata_cache: Dict[str, Any] = {}
_jwks_cache: Dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Provider discovery
# ---------------------------------------------------------------------------


async def metadata() -> Dict[str, Any]:
    """Fetch and cache the provider metadata.

    Endpoints are always taken from discovery rather than hardcoded, so the
    provider can move or add them without the RP changing.
    """
    if not _metadata_cache:
        async with httpx.AsyncClient(timeout=10, verify=VERIFY_TLS) as client:
            resp = await client.get(f"{ISSUER}/.well-known/openid-configuration")
            resp.raise_for_status()
            _metadata_cache.update(resp.json())
    return _metadata_cache


async def jwks(force: bool = False) -> Dict[str, Any]:
    """Fetch and cache the JWKS.

    ``force`` refetches after a ``kid`` miss, which is what happens the first
    time the provider rotates its signing key. An RP that caches the JWKS
    forever breaks on rotation; one that refetches per request hammers the
    provider. Refetching only on a miss is the correct middle.
    """
    if force or not _jwks_cache:
        meta = await metadata()
        async with httpx.AsyncClient(timeout=10, verify=VERIFY_TLS) as client:
            resp = await client.get(meta["jwks_uri"])
            resp.raise_for_status()
            _jwks_cache.clear()
            _jwks_cache.update(resp.json())
    return _jwks_cache


# ---------------------------------------------------------------------------
# PKCE + ID token verification
# ---------------------------------------------------------------------------


def pkce_pair() -> tuple:
    """Return a fresh (verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def expected_at_hash(access_token: str) -> str:
    """OIDC Core 3.1.3.6: base64url of the left half of SHA-256(access_token)."""
    digest = hashlib.sha256(access_token.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode()


async def verify_id_token(
    id_token: str, nonce: Optional[str], access_token: Optional[str] = None
) -> Dict[str, Any]:
    """Verify an ID token properly.

    The parts an RP must not skip, in order of how often they are skipped:

    - **Select the key by ``kid``.** The JWKS holds more than one key while a
      rotation's grace window is open. Assuming ``keys[0]`` works right up
      until the provider rotates, then breaks.
    - **Verify ``nonce`` yourself.** No JWT library checks it: it is an
      application-level replay defence, and the value must be the one this RP
      generated for this specific authorization request.
    - **Verify ``at_hash``** when an access token came back, which is what
      binds the two together and stops an attacker substituting a different
      access token.
    """
    meta = await metadata()
    header = jwt.get_unverified_header(id_token)
    kid = header.get("kid")

    key_set = await jwks()
    match = [k for k in key_set.get("keys", []) if k.get("kid") == kid]
    if not match:
        # Unknown kid: the provider has probably rotated. Refetch once.
        key_set = await jwks(force=True)
        match = [k for k in key_set.get("keys", []) if k.get("kid") == kid]
    if not match:
        raise ValueError(f"no published key matches kid {kid!r}")

    public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(match[0]))
    claims = jwt.decode(
        id_token,
        public_key,
        algorithms=[header.get("alg", "RS256")],
        audience=CLIENT_ID,
        issuer=meta["issuer"],
    )

    if nonce is not None and claims.get("nonce") != nonce:
        raise ValueError("nonce mismatch — possible replay")

    if access_token and "at_hash" in claims:
        if claims["at_hash"] != expected_at_hash(access_token):
            raise ValueError("at_hash mismatch — access token does not belong")

    return claims


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------


def session_of(request: Request) -> Optional[Dict[str, Any]]:
    sid = request.cookies.get("rp_session")
    return _SESSIONS.get(sid) if sid else None


def _page(body: str, title: str = "tx.wtf reference RP") -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<style>
body{{font-family:system-ui,sans-serif;background:#0f1115;color:#e6e6e6;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
.card{{background:#181b21;border:1px solid #2a2e37;border-radius:12px;
padding:28px 32px;max-width:640px;width:100%}}
h1{{font-size:20px;margin:0 0 8px}}
p{{color:#9aa0aa;font-size:13px}}
pre{{background:#0f1115;border:1px solid #2a2e37;border-radius:8px;padding:12px;
overflow-x:auto;font-size:12px;color:#cfd3da}}
a.btn{{display:inline-block;background:#3b82f6;color:#fff;text-decoration:none;
padding:10px 16px;border-radius:8px;font-size:14px;margin-right:8px}}
a.sec{{background:#2a2e37}}
.ok{{color:#4ade80}}
</style></head><body><div class="card">{body}</div></body></html>"""
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/")
async def home(request: Request):
    sess = session_of(request)
    if not sess:
        return _page(
            "<h1>tx.wtf OIDC reference relying party</h1>"
            "<p>A real external application. Signing in performs the full "
            "Authorization Code + PKCE flow against the live provider.</p>"
            f"<p>Issuer: <code>{ISSUER}</code><br>Client: <code>{CLIENT_ID}</code></p>"
            '<a class="btn" href="/login">Sign in with tx.wtf</a>'
        )

    claims = sess["claims"]
    return _page(
        f'<h1 class="ok">Signed in as {claims.get("preferred_username")}</h1>'
        "<p>These claims came from an ID token this RP verified against the "
        "provider's published JWKS.</p>"
        f"<pre>{json.dumps(claims, indent=2)}</pre>"
        f"<p>UserInfo response:</p><pre>{json.dumps(sess.get('userinfo'), indent=2)}</pre>"
        '<a class="btn" href="/refresh">Refresh tokens</a>'
        '<a class="btn sec" href="/logout">Sign out</a>'
    )


@app.get("/login")
async def login():
    """Start the flow: PKCE + state + nonce, then redirect to the provider."""
    meta = await metadata()
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)

    # state and nonce are held server-side against this state value; the
    # callback below refuses anything it did not originate.
    _PENDING[state] = {"verifier": verifier, "nonce": nonce}

    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPE,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    target = f"{meta['authorization_endpoint']}?{urlencode(params)}"
    return RedirectResponse(target, status_code=302)


@app.get("/callback")
async def callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
):
    if error:
        return _page(
            f"<h1>Authorization failed</h1><pre>{error}\n{error_description}</pre>"
            '<a class="btn" href="/">Back</a>'
        )

    # Reject any callback this RP did not originate. Without this check the
    # callback is a CSRF sink: an attacker can feed their own code and get the
    # victim's browser logged into the attacker's account.
    pending = _PENDING.pop(state, None)
    if pending is None:
        return _page(
            "<h1>Rejected</h1><p>Unknown or replayed <code>state</code>.</p>"
            '<a class="btn" href="/">Back</a>'
        )

    meta = await metadata()
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": pending["verifier"],
        "client_id": CLIENT_ID,
    }
    auth = None
    if CLIENT_SECRET:
        # client_secret_basic keeps the secret out of the request body.
        auth = (CLIENT_ID, CLIENT_SECRET)

    async with httpx.AsyncClient(timeout=10, verify=VERIFY_TLS) as client:
        token_resp = await client.post(meta["token_endpoint"], data=data, auth=auth)
    if token_resp.status_code != 200:
        return _page(
            f"<h1>Token exchange failed</h1><pre>{token_resp.status_code}\n"
            f"{token_resp.text}</pre>"
        )
    tokens = token_resp.json()

    try:
        claims = await verify_id_token(
            tokens["id_token"], pending["nonce"], tokens.get("access_token")
        )
    except Exception as exc:
        return _page(f"<h1>ID token rejected</h1><pre>{exc}</pre>")

    async with httpx.AsyncClient(timeout=10, verify=VERIFY_TLS) as client:
        ui = await client.get(
            meta["userinfo_endpoint"],
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
    userinfo = ui.json() if ui.status_code == 200 else {"error": ui.status_code}

    sid = secrets.token_urlsafe(24)
    _SESSIONS[sid] = {
        "claims": claims,
        "tokens": tokens,
        "userinfo": userinfo,
        "at": time.time(),
    }
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie("rp_session", sid, httponly=True, samesite="lax", path="/")
    return resp


@app.get("/refresh")
async def refresh(request: Request):
    sess = session_of(request)
    if not sess:
        return RedirectResponse("/", status_code=302)
    refresh_token = sess["tokens"].get("refresh_token")
    if not refresh_token:
        return _page(
            "<h1>No refresh token</h1><p>Request the <code>offline_access</code> "
            "scope to receive one.</p><a class='btn' href='/'>Back</a>"
        )

    meta = await metadata()
    async with httpx.AsyncClient(timeout=10, verify=VERIFY_TLS) as client:
        resp = await client.post(
            meta["token_endpoint"],
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CLIENT_ID,
            },
            auth=(CLIENT_ID, CLIENT_SECRET) if CLIENT_SECRET else None,
        )
    if resp.status_code != 200:
        return _page(
            f"<h1>Refresh failed</h1><pre>{resp.status_code}\n{resp.text}</pre>"
        )

    tokens = resp.json()
    # Refresh tokens ROTATE: the old one is dead the moment this succeeds, and
    # presenting it again trips reuse detection and revokes the whole grant.
    # Persist the new one atomically.
    sess["tokens"] = tokens
    sess["claims"] = await verify_id_token(
        tokens["id_token"], None, tokens.get("access_token")
    )
    return _page(
        "<h1 class='ok'>Tokens refreshed</h1>"
        "<p>The provider rotated the refresh token; this RP stored the "
        "successor.</p>"
        f"<pre>{json.dumps({k: (v[:24] + '…' if isinstance(v, str) and len(v) > 24 else v) for k, v in tokens.items()}, indent=2)}</pre>"
        '<a class="btn" href="/">Back</a>'
    )


@app.get("/logout")
async def logout(request: Request):
    """RP-initiated logout: end the session here AND at the provider."""
    sess = session_of(request)
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie("rp_session", path="/")

    if sess:
        sid = request.cookies.get("rp_session")
        _SESSIONS.pop(sid, None)
        meta = await metadata()
        end_session = meta.get("end_session_endpoint")
        if end_session:
            id_token = sess["tokens"].get("id_token", "")
            return RedirectResponse(
                f"{end_session}?id_token_hint={id_token}"
                f"&post_logout_redirect_uri={BASE_URL}/",
                status_code=302,
            )
    return resp
