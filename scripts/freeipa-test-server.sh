#!/usr/bin/env bash
# A throwaway FreeIPA server for txwtf's FreeIPA integration tests
# (tests/test_freeipa_integration.py, docs/INTEGRATION_TESTING.md).
#
#   scripts/freeipa-test-server.sh start [name]    # launch + wait
#   scripts/freeipa-test-server.sh launch [name]   # start the install, return at once
#   scripts/freeipa-test-server.sh wait [name]     # wait for it, then print the env
#   scripts/freeipa-test-server.sh stop [name]
#
# `launch` runs the official freeipa-container image with Docker (or Podman).
# `wait` waits for the unattended install to finish (5-25 minutes, depending
# on the host), copies out the IPA CA, and prints the TXWTF_TEST_FREEIPA_*
# variables the tests read, for `>> $GITHUB_ENV` or `set -a; . file`:
#
#   TXWTF_TEST_FREEIPA_SERVER          the server's name (ipa.txwtf.test)
#   TXWTF_TEST_FREEIPA_ADDRESS         127.0.0.1:<the published port>
#   TXWTF_TEST_FREEIPA_CA_FILE         the IPA CA certificate
#   TXWTF_TEST_FREEIPA_ADMIN_PASSWORD  the admin password (random per run)
#
# The image is AlmaLinux 9 with FreeIPA 4.13.4: the AlmaLinux 10 one needs an
# x86-64-v3 CPU. The container runs systemd, so it gets the host's cgroup
# namespace with /sys/fs/cgroup writable, the freeipa-container README's
# setting for Docker on cgroups v2 without userns remapping.
set -euo pipefail

IMAGE="${FREEIPA_IMAGE:-quay.io/freeipa/freeipa-server:almalinux-9-4.13.4}"
NAME="${2:-txwtf-freeipa-test}"
SERVER_NAME="${FREEIPA_HOSTNAME:-ipa.txwtf.test}"
REALM="${FREEIPA_REALM:-TXWTF.TEST}"
DOMAIN="${FREEIPA_DOMAIN:-txwtf.test}"
PORT="${FREEIPA_PORT:-}"  # empty: Docker picks a free one
TIMEOUT="${FREEIPA_START_TIMEOUT:-2700}"
STATE_DIR="${FREEIPA_STATE_DIR:-$PWD/.freeipa-test}"
DOCKER="${DOCKER:-docker}"

die() {
	echo "freeipa-test-server: $*" >&2
	exit 1
}

logs() {
	"$DOCKER" logs "$NAME" 2>&1 | grep -v 'Failed to replace specifiers' | tail -n "${1:-40}" >&2 || true
}

launch() {
	command -v "$DOCKER" >/dev/null || die "$DOCKER is not installed"
	[ -f /sys/fs/cgroup/cgroup.controllers ] || die "needs a cgroups v2 host"
	password="${FREEIPA_ADMIN_PASSWORD:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')}"
	mkdir -p "$STATE_DIR"
	(umask 077 && printf '%s' "$password" >"$STATE_DIR/admin.pw")
	"$DOCKER" rm -f "$NAME" >/dev/null 2>&1 || true
	"$DOCKER" volume rm "$NAME-data" >/dev/null 2>&1 || true
	"$DOCKER" volume create "$NAME-data" >/dev/null
	# PASSWORD sets both the Directory Manager and admin passwords. The image
	# hands it to ipa-server-install as arguments, so `ps` on the host shows
	# it while the install runs: it is random per start, for a throwaway
	# server, and never a real one.
	"$DOCKER" run -d --name "$NAME" -h "$SERVER_NAME" --read-only \
		--sysctl net.ipv6.conf.all.disable_ipv6=0 \
		--cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
		-v "$NAME-data:/data" \
		-e PASSWORD="$password" \
		-p "127.0.0.1:${PORT}:443" \
		"$IMAGE" \
		ipa-server-install -U -r "$REALM" -n "$DOMAIN" --no-ntp --skip-mem-check >/dev/null
}

wait_ready() {
	deadline=$((SECONDS + TIMEOUT))
	until "$DOCKER" logs "$NAME" 2>&1 | grep -q 'FreeIPA server configured'; do
		if "$DOCKER" logs "$NAME" 2>&1 | grep -q -E 'configuration failed|command failed'; then
			logs 60
			die "the FreeIPA install failed"
		fi
		if [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)" != true ]; then
			logs 60
			die "the container stopped"
		fi
		[ "$SECONDS" -lt "$deadline" ] || {
			logs 60
			die "the install did not finish in ${TIMEOUT}s"
		}
		sleep 10
	done
	"$DOCKER" cp "$NAME:/etc/ipa/ca.crt" "$STATE_DIR/ca.crt"
	published="$("$DOCKER" port "$NAME" 443/tcp | sed -n 's/^127\.0\.0\.1:\([0-9]*\)$/\1/p' | head -n 1)"
	[ -n "$published" ] || die "no published port for 443"
	cat <<EOF
TXWTF_TEST_FREEIPA_SERVER=$SERVER_NAME
TXWTF_TEST_FREEIPA_ADDRESS=127.0.0.1:$published
TXWTF_TEST_FREEIPA_CA_FILE=$STATE_DIR/ca.crt
TXWTF_TEST_FREEIPA_ADMIN_PASSWORD=$(cat "$STATE_DIR/admin.pw")
EOF
}

case "${1:-}" in
start)
	launch
	wait_ready
	;;
launch)
	launch
	;;
wait)
	wait_ready
	;;
stop)
	"$DOCKER" rm -f "$NAME" >/dev/null 2>&1 || true
	"$DOCKER" volume rm "$NAME-data" >/dev/null 2>&1 || true
	rm -rf "$STATE_DIR"
	;;
logs)
	logs 200
	;;
*)
	echo "usage: $0 start|launch|wait|stop|logs [name]" >&2
	exit 2
	;;
esac
