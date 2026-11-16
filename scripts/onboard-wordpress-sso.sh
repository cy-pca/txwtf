#!/usr/bin/env bash
#
# Put "Sign in with tx.wtf" on one WordPress site.
#
#   onboard-wordpress-sso.sh <domain> <docroot> <client_id> <client_secret>
#
# Run ON the web host, as a user with passwordless sudo. The secret is read
# from argv, so call it over ssh with the secret on stdin rather than the
# command line where possible -- see scripts/onboard-wordpress-sso.md.
#
# Idempotent: safe to re-run. It installs or upgrades the plugin, refreshes the
# mu-plugin, and rewrites the settings, but never touches content or users.
#
# WHY THE MU-PLUGIN IS NOT OPTIONAL
# ---------------------------------
# tx.wtf mandates PKCE S256 on every authorization with no per-client opt-out,
# and no released version of the OpenID Connect Generic plugin sends it
# (oidc-wp/openid-connect-generic#399). Without wp-content/mu-plugins/
# txwtf-sso.php every login fails at the authorize step. The shim ships
# alongside this script.

set -euo pipefail

DOMAIN="${1:?usage: $0 <domain> <docroot> <client_id> <client_secret>}"
DOCROOT="${2:?missing docroot}"
CLIENT_ID="${3:?missing client_id}"
CLIENT_SECRET="${4:?missing client_secret}"

# A secret in argv is visible in ps to every user on the box. Pass "-" and put
# it in CLIENT_SECRET_FILE instead; the file is consumed and removed.
if [ "$CLIENT_SECRET" = "-" ]; then
    : "${CLIENT_SECRET_FILE:?pass CLIENT_SECRET_FILE when the secret is dash}"
    CLIENT_SECRET=$(cat "$CLIENT_SECRET_FILE")
    shred -u "$CLIENT_SECRET_FILE" 2>/dev/null || rm -f "$CLIENT_SECRET_FILE"
fi

ISSUER="https://tx.wtf"
# 3.11.0 was the release that added JWKS signature verification; everything
# before it accepted forgeable ID tokens. 3.11.3 is the first with the
# configurable issuer setting.
MIN_VERSION="3.11.3"
SHIM_SRC="${SHIM_SRC:-/tmp/txwtf-sso.php}"

say() { printf '  %s\n' "$*"; }

[ -d "$DOCROOT" ] || { echo "FATAL: no such docroot: $DOCROOT" >&2; exit 1; }
[ -f "$DOCROOT/wp-config.php" ] || { echo "FATAL: not a WordPress root: $DOCROOT" >&2; exit 1; }
[ -f "$SHIM_SRC" ] || { echo "FATAL: shim not found at $SHIM_SRC" >&2; exit 1; }

WPUSER=$(stat -c '%U' "$DOCROOT")
wpx() { sudo -u "$WPUSER" wp --path="$DOCROOT" "$@"; }

echo "=== $DOMAIN ($DOCROOT, running as $WPUSER) ==="

# 1. plugin
if wpx plugin is-installed daggerhart-openid-connect-generic 2>/dev/null; then
    wpx plugin update daggerhart-openid-connect-generic >/dev/null 2>&1 || true
else
    wpx plugin install daggerhart-openid-connect-generic >/dev/null 2>&1
fi
VER=$(wpx plugin get daggerhart-openid-connect-generic --field=version 2>/dev/null || echo 0)
say "plugin version: $VER"

# Refuse rather than warn: below the floor the plugin does not verify ID token
# signatures, so "working" and "accepting forged tokens" look identical.
if [ "$(printf '%s\n%s\n' "$MIN_VERSION" "$VER" | sort -V | head -1)" != "$MIN_VERSION" ]; then
    echo "FATAL: plugin $VER is below the $MIN_VERSION floor; refusing to configure" >&2
    exit 1
fi

# 2. the PKCE shim
sudo install -d -o "$WPUSER" -g "$WPUSER" "$DOCROOT/wp-content/mu-plugins"
sudo install -o "$WPUSER" -g "$WPUSER" -m 0644 "$SHIM_SRC" "$DOCROOT/wp-content/mu-plugins/txwtf-sso.php"
say "mu-plugin: installed"

# 3. settings
SETTINGS=$(cat <<JSON
{
  "login_type": "button",
  "client_id": "$CLIENT_ID",
  "client_secret": "$CLIENT_SECRET",
  "scope": "openid profile email groups",
  "endpoint_login": "$ISSUER/oauth/authorize",
  "endpoint_userinfo": "$ISSUER/oauth/userinfo",
  "endpoint_token": "$ISSUER/oauth/token",
  "endpoint_end_session": "$ISSUER/oauth/logout",
  "endpoint_jwks": "$ISSUER/.well-known/jwks.json",
  "issuer": "$ISSUER",
  "identity_key": "preferred_username",
  "nickname_key": "preferred_username",
  "email_format": "{email}",
  "displayname_format": "{name}",
  "identify_with_username": true,
  "link_existing_users": true,
  "create_if_does_not_exist": true,
  "redirect_user_back": true,
  "redirect_on_logout": true,
  "enable_logging": true,
  "log_limit": 1000,
  "no_sslverify": false,
  "alternate_redirect_uri": false,
  "token_refresh_enable": false,
  "enforce_privacy": false,
  "state_time_limit": 180
}
JSON
)
printf '%s' "$SETTINGS" | wpx option update openid_connect_generic_settings --format=json >/dev/null
wpx plugin activate daggerhart-openid-connect-generic >/dev/null 2>&1 || true
say "settings written, plugin active"

# 4. close local self-registration
#
# Once identity comes from tx.wtf, a site's own signup form is a second,
# unmanaged way in -- it bypasses the group-to-role mapping entirely, so an
# account created there answers to nobody's deprovisioning. Safe to disable:
# the plugin creates SSO users through its own create_if_does_not_exist
# setting and never consults users_can_register (verified against 3.11.3), so
# turning this off closes the public form without breaking SSO onboarding.
BEFORE=$(wpx option get users_can_register 2>/dev/null || echo "?")
if [ "$BEFORE" = "0" ]; then
    say "local registration: already disabled"
else
    wpx option update users_can_register 0 >/dev/null
    say "local registration: DISABLED (was $BEFORE)"
fi

# 5. prove it, rather than assume it
URL=$(wpx eval 'echo OpenID_Connect_Generic::instance()->client_wrapper->get_authentication_url();' 2>/dev/null || true)
CHALLENGES=$(printf '%s' "$URL" | grep -o 'code_challenge=' | wc -l | tr -d ' ')
METHOD_OK=$(printf '%s' "$URL" | grep -c 'code_challenge_method=S256' || true)

if [ "$CHALLENGES" = "1" ] && [ "$METHOD_OK" = "1" ]; then
    say "VERIFIED: login URL carries exactly one S256 challenge"
else
    echo "FATAL: login URL has $CHALLENGES challenge(s), S256 method match=$METHOD_OK" >&2
    echo "  Without exactly one S256 challenge every login will be refused." >&2
    exit 1
fi

REDIRECT=$(printf '%s' "$URL" | tr '&' '\n' | grep '^redirect_uri=' | cut -d= -f2-)
say "redirect_uri (must be registered byte-for-byte): $(printf '%s' "$REDIRECT" | python3 -c 'import sys,urllib.parse; print(urllib.parse.unquote(sys.stdin.read()))' 2>/dev/null || printf '%s' "$REDIRECT")"
echo
