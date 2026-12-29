#!/usr/bin/env bash
# Start a throwaway PostgreSQL for the demo. SYNTHETIC DATA ONLY.
#
# - Listens on 127.0.0.1 only, password (scram-sha-256) auth, no trust. No Unix
#   socket: nothing here uses one, and some containers do not allow them.
# - Two roles: iapi_admin (superuser, used only by this script) and
#   iapi_app (no superuser/createdb/createrole; owns iapi_demo and iapi_test
#   and nothing else). The server refuses to run as anything stronger.
# - Passwords are random and kept in $IAPI_PG_DIR/pgpass (0600); point
#   PGPASSFILE at it. Nothing outside $IAPI_PG_DIR is touched.
# Stop it with: pg_ctl -D "$IAPI_PG_DIR/data" stop
set -euo pipefail
umask 077
IAPI_PG_DIR="${IAPI_PG_DIR:-$PWD/.iapi-pg}"
PORT="${IAPI_PG_PORT:-55432}"
BIN="${PG_BIN:-$(dirname "$(command -v initdb || ls /usr/lib/postgresql/*/bin/initdb /opt/homebrew/opt/postgresql@16/bin/initdb 2>/dev/null | head -1)")}"
[ -x "$BIN/initdb" ] || { echo "initdb not found; set PG_BIN to PostgreSQL's bin directory" >&2; exit 1; }
PASSFILE="$IAPI_PG_DIR/pgpass"
rand() { od -An -tx1 -N24 /dev/urandom | tr -d ' \n'; }

if [ ! -d "$IAPI_PG_DIR/data" ]; then
  mkdir -p "$IAPI_PG_DIR"
  ADMIN_PW=$(rand); APP_PW=$(rand)
  printf '%s\n' "$ADMIN_PW" > "$IAPI_PG_DIR/.admin-pw"
  "$BIN/initdb" -D "$IAPI_PG_DIR/data" -U iapi_admin --pwfile="$IAPI_PG_DIR/.admin-pw" \
    --auth-host=scram-sha-256 --auth-local=scram-sha-256 >/dev/null
  rm -f "$IAPI_PG_DIR/.admin-pw"
  {
    echo "127.0.0.1:$PORT:*:iapi_admin:$ADMIN_PW"
    echo "127.0.0.1:$PORT:*:iapi_app:$APP_PW"
  } > "$PASSFILE"
  chmod 600 "$PASSFILE"
  FRESH=1
fi
# Already running (for example only the Go server was stopped): just print the settings again.
if ! "$BIN/pg_ctl" -D "$IAPI_PG_DIR/data" status >/dev/null 2>&1; then
  "$BIN/pg_ctl" -D "$IAPI_PG_DIR/data" -l "$IAPI_PG_DIR/log" \
    -o "-p $PORT -c unix_socket_directories='' -c listen_addresses=127.0.0.1" start
  sleep 1
fi
export PGPASSFILE="$PASSFILE"
ADMIN="postgres://iapi_admin@127.0.0.1:$PORT/postgres"
if [ "${FRESH:-0}" = 1 ]; then
  APP_PW=$(awk -F: '$4=="iapi_app"{print $5}' "$PASSFILE")
  "$BIN/psql" -v ON_ERROR_STOP=1 -q "$ADMIN" <<SQL
CREATE ROLE iapi_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '$APP_PW';
REVOKE ALL ON DATABASE postgres FROM PUBLIC;
CREATE DATABASE iapi_demo OWNER iapi_app;
CREATE DATABASE iapi_test OWNER iapi_app;
REVOKE ALL ON DATABASE iapi_demo, iapi_test FROM PUBLIC;
GRANT CONNECT, CREATE, TEMPORARY ON DATABASE iapi_demo, iapi_test TO iapi_app;
SQL
fi
echo "export PGPASSFILE=$PASSFILE"
echo "export IAPI_DATABASE_URL=postgres://iapi_app@127.0.0.1:$PORT/iapi_demo"
echo "export IAPI_TEST_DATABASE_URL=postgres://iapi_app@127.0.0.1:$PORT/iapi_test"
