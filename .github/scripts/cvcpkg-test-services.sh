#!/usr/bin/env bash
# Run cvcpkg's PostgreSQL and Valkey for a test lane, as the runner's user:
# no systemd, no sudo, no Docker. The same packages and versions as
# deploy/systemd/install-services.sh, so the tests meet the servers prod moves
# to (docs/roadmap/TRAFFIC_ANALYTICS.md, section 9).
#
#   cvcpkg-test-services.sh start DIR   install into DIR, start both servers,
#                                       print the URLs as KEY=VALUE lines
#   cvcpkg-test-services.sh stop DIR    stop both servers (always safe)
#
# Each server listens on 127.0.0.1 on a free port picked at start, so lanes
# sharing a runner host never collide. The cluster's superuser is txwtf_test
# with a random password; it owns the txwtf_test database and may create the
# per-worker ones tests/conftest.py makes. Logs: DIR/postgres.log,
# DIR/valkey.log. Needs the cvcpkg CLI at $CVCPKG (default: cvcpkg on PATH).
set -euo pipefail

PG_VERSION="${PG_VERSION:-18.4}"
VALKEY_VERSION="${VALKEY_VERSION:-9.1.2}"
CVCPKG="${CVCPKG:-cvcpkg}"

usage() { echo "usage: $0 start|stop DIR" >&2; exit 2; }
[ $# -eq 2 ] || usage
action="$1"
dir="$2"
pg="$dir/postgresql-$PG_VERSION"
valkey="$dir/valkey-$VALKEY_VERSION"

free_port() {
  python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

case "$action" in
  start)
    mkdir -p "$dir"
    dir="$(cd "$dir" && pwd)"
    pg="$dir/postgresql-$PG_VERSION"
    valkey="$dir/valkey-$VALKEY_VERSION"
    # Progress goes to stderr: stdout carries only the KEY=VALUE lines.
    {
      "$CVCPKG" install "postgresql-server==$PG_VERSION" "postgresql-client==$PG_VERSION" --prefix "$pg"
      "$CVCPKG" install "valkey==$VALKEY_VERSION" --prefix "$valkey"
    } >&2
    "$pg/bin/postgres" --version >&2
    "$valkey/bin/valkey-server" --version >&2

    password="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    pwfile="$dir/pgpass.tmp"
    ( umask 077; printf '%s\n' "$password" > "$pwfile" )
    # As install-services.sh initializes prod's cluster.
    "$pg/bin/initdb" -D "$dir/pgdata" -U txwtf_test --pwfile="$pwfile" \
      --auth-host=scram-sha-256 --auth-local=trust \
      --encoding=UTF8 --locale=C.UTF-8 >&2
    rm -f "$pwfile"

    pg_port="$(free_port)"
    mkdir -p "$dir/sock"
    # No fsync: every test drops and recreates the schema, and with each
    # commit waiting on WalSync the lane ran several times longer. A crash
    # loses nothing a throwaway cluster needs.
    "$pg/bin/pg_ctl" -D "$dir/pgdata" -l "$dir/postgres.log" -w -t 60 \
      -o "-c listen_addresses=127.0.0.1 -p $pg_port -c unix_socket_directories=$dir/sock -c fsync=off -c synchronous_commit=off -c full_page_writes=off" \
      start >&2
    "$pg/bin/createdb" -h "$dir/sock" -p "$pg_port" -U txwtf_test txwtf_test
    "$pg/bin/psql" -h "$dir/sock" -p "$pg_port" -U txwtf_test -d txwtf_test -tAc 'SELECT version()' >&2

    valkey_port="$(free_port)"
    "$valkey/bin/valkey-server" --bind 127.0.0.1 --port "$valkey_port" \
      --save '' --appendonly no --daemonize yes \
      --dir "$dir" --pidfile "$dir/valkey.pid" --logfile "$dir/valkey.log"
    for _ in $(seq 1 30); do
      [ "$("$valkey/bin/valkey-cli" -p "$valkey_port" ping 2>/dev/null)" = PONG ] && break
      sleep 1
    done
    [ "$("$valkey/bin/valkey-cli" -p "$valkey_port" ping)" = PONG ] || { echo "Valkey did not come up" >&2; exit 1; }
    "$valkey/bin/valkey-cli" -p "$valkey_port" info server | grep -E '^valkey_version' >&2

    echo "TXWTF_PG_URL=postgresql+asyncpg://txwtf_test:$password@127.0.0.1:$pg_port/txwtf_test"
    echo "TXWTF_REDIS_URL=redis://127.0.0.1:$valkey_port/0"
    ;;
  stop)
    if [ -x "$pg/bin/pg_ctl" ] && [ -f "$dir/pgdata/postmaster.pid" ]; then
      "$pg/bin/pg_ctl" -D "$dir/pgdata" -m fast -w stop || true
    fi
    if [ -f "$dir/valkey.pid" ]; then
      kill "$(cat "$dir/valkey.pid")" 2>/dev/null || true
    fi
    ;;
  *) usage ;;
esac
