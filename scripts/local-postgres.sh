#!/usr/bin/env bash
# Start a throwaway PostgreSQL on 127.0.0.1 for the demo. Nothing outside
# $IAPI_PG_DIR is touched; stop it with: pg_ctl -D "$IAPI_PG_DIR/data" stop
set -euo pipefail
IAPI_PG_DIR="${IAPI_PG_DIR:-$PWD/.iapi-pg}"
PORT="${IAPI_PG_PORT:-55432}"
BIN="${PG_BIN:-$(dirname "$(command -v initdb || ls /usr/lib/postgresql/*/bin/initdb /opt/homebrew/opt/postgresql@16/bin/initdb 2>/dev/null | head -1)")}"
[ -x "$BIN/initdb" ] || { echo "initdb not found; set PG_BIN to PostgreSQL's bin directory" >&2; exit 1; }
if [ ! -d "$IAPI_PG_DIR/data" ]; then
  mkdir -p "$IAPI_PG_DIR"
  "$BIN/initdb" -D "$IAPI_PG_DIR/data" -A trust -U iapi >/dev/null
fi
"$BIN/pg_ctl" -D "$IAPI_PG_DIR/data" -l "$IAPI_PG_DIR/log" \
  -o "-p $PORT -k $IAPI_PG_DIR -c listen_addresses=127.0.0.1" start
sleep 1
for db in iapi_demo iapi_test; do
  "$BIN/psql" "postgres://iapi@127.0.0.1:$PORT/postgres" -tAc "SELECT 1 FROM pg_database WHERE datname='$db'" | grep -q 1 \
    || "$BIN/psql" "postgres://iapi@127.0.0.1:$PORT/postgres" -c "CREATE DATABASE $db" >/dev/null
done
echo "IAPI_DATABASE_URL=postgres://iapi@127.0.0.1:$PORT/iapi_demo"
echo "IAPI_TEST_DATABASE_URL=postgres://iapi@127.0.0.1:$PORT/iapi_test"
