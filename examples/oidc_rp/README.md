# tx.wtf OIDC reference relying party

A complete, runnable OpenID Connect relying party, plus a verification script
that drives the whole flow and tells you which step broke.

Use it to:

- **Prove a deployment works** before pointing a real application at it.
- **Copy from** when integrating an actual relying party — everything an RP has
  to get right is in [`app.py`](app.py), commented, including the parts that
  are easy to skip and dangerous to skip.

## Try it against a local deployment

```bash
# 1. A database and an account to log in with
txwtf init-db --db-file dev.db --root-username you --root-password 'pick-one'

# 2. Register this RP
txwtf register-oidc-client --db-file dev.db \
    --name "Reference RP" \
    --redirect-uri http://localhost:8099/callback \
    --scopes "openid profile email groups offline_access"

# 3. Start the provider. It must be HTTPS: the OIDC issuer is always an
#    https URL, so the endpoints it advertises are unreachable over plain
#    http and an RP following discovery will fail. For local work a
#    self-signed certificate is fine.
txwtf backend --db-file dev.db --port 8086   # behind TLS

# 4. Start this RP
export TXWTF_RP_ISSUER=https://localhost:8086
export TXWTF_RP_CLIENT_ID=...        # printed in step 2
export TXWTF_RP_CLIENT_SECRET=...    # printed in step 2
export TXWTF_RP_INSECURE_TLS=1       # ONLY for a self-signed dev cert
python -m uvicorn examples.oidc_rp.app:app --port 8099
```

Open <http://localhost:8099> and sign in.

## Verify without clicking

```bash
python -m examples.oidc_rp.verify_flow \
    --issuer https://localhost:8086 \
    --rp http://localhost:8099 \
    --username you --password 'pick-one' \
    --insecure
```

It behaves like a browser — cookie jar, redirects, form posts with CSRF
tokens — and asserts every step:

```
Discovery
  [ok]   metadata document
  [ok]   issuer matches the URL it is served from — https://localhost:8086
  [ok]   advertises revocation_endpoint
  ...
Authorization
  [ok]   RP uses PKCE S256
  [ok]   RP sends state
  [ok]   login form carries a CSRF token
Consent
  [ok]   redirect target is the registered URI
  [ok]   state echoed unchanged
Token exchange (performed by the RP)
  [ok]   ID token carried at_hash
Refresh
  [ok]   RP rotated its refresh token
Logout
  [ok]   provider handled RP-initiated logout

All checks passed. The relying party integration works end to end.
```

Exit status is 0 only if every check passed, so it works as a smoke test in a
deploy pipeline.

## What an RP has to get right

These are the things that are easy to omit and cause either a broken
integration or a security hole. All of them are implemented in `app.py`:

| Requirement | Why |
| --- | --- |
| Select the verification key by `kid` | The JWKS holds several keys during a rotation grace window. Assuming `keys[0]` works until the provider rotates, then breaks. |
| Refetch the JWKS on a `kid` miss | Caching forever breaks on rotation; refetching per request hammers the provider. |
| Verify `nonce` yourself | No JWT library checks it — it is an application-level replay defence. |
| Verify `at_hash` | Binds the ID token to the access token issued with it. |
| Verify `state` on the callback | Without it the callback is a CSRF sink: an attacker can feed their own code and log your user into *their* account. |
| Store the rotated refresh token | Refresh tokens rotate. Reusing the old one trips reuse detection and revokes the whole grant. |
| Take endpoints from discovery | The provider can move or add endpoints without you changing code. |

## Onboarding a real application

The same steps, with the real values:

1. Register it, with every exact redirect URI it will use. Matching is exact —
   no wildcards, no trailing-slash tolerance.
2. Add `offline_access` to its scopes only if it genuinely needs long-lived
   access; that is what unlocks refresh tokens.
3. Set `post_logout_redirect_uris` if it will use RP-initiated logout.
4. Record the `client_secret` at registration — only a hash is kept.
5. Run `verify_flow.py` against it before switching real users over.

See [`docs/OIDC.md`](../../docs/OIDC.md) for the full integration guide and the
list of current limitations.
