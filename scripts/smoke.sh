#!/usr/bin/env bash
# Narrow smoke test on a fresh install: throwaway PostgreSQL + the server with
# your own signed-in `codex app-server` as the planner.
#
#   real model proposal -> separate apply -> add a row
#   -> second request extends the SAME API -> apply -> add a row
#   -> restore to v1 (409 reports the loss + confirm token, then confirm)
#   -> data is byte-identical to v1 (the v2 row is in the saved snapshot)
#
# Everything lives in one new temp directory and is stopped at the end.
# Loopback only. Synthetic data only. No service is installed, nothing is
# exposed, no auth file is read or copied (Codex uses its own sign-in).
#
#   scripts/smoke.sh                  # planner: your codex app-server (2 model calls)
#   IAPI_SMOKE_PLANNER=mock scripts/smoke.sh   # same flow, no model (checks the plumbing)
#
# Optional: IAPI_SMOKE_PG_PORT (55433), IAPI_SMOKE_PORT (8788),
#           IAPI_CODEX_BIN (codex on PATH), IAPI_BIN (prebuilt server binary),
#           IAPI_SMOKE_PLANNER_TIMEOUT (server -planner-timeout, e.g. 4m; default 2m),
#           IAPI_SMOKE_KEEP=1 (keep the temp directory for inspection).
# No step is retried automatically. A planner 503 stores nothing; run again.
# Exit status 0 means every check passed. Transcript: $WORK/smoke.log.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLANNER="${IAPI_SMOKE_PLANNER:-codex}"
PG_PORT="${IAPI_SMOKE_PG_PORT:-55433}"
PORT="${IAPI_SMOKE_PORT:-8788}"
URL="http://127.0.0.1:$PORT"
CODEX="${IAPI_CODEX_BIN:-codex}"

die() { echo "SMOKE FAIL: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 not found ($2)"; }
need curl "comes with macOS"
[ -n "${IAPI_BIN:-}" ] || need go "Go 1.25 or newer: https://go.dev/dl/"
if [ "$PLANNER" = codex ]; then
  need "$CODEX" "install Codex and run: codex login (Sign in with ChatGPT)"
elif [ "$PLANNER" != mock ]; then
  die "IAPI_SMOKE_PLANNER must be codex or mock"
fi
PG_BIN="${PG_BIN:-$(dirname "$(command -v initdb 2>/dev/null || ls /opt/homebrew/opt/postgresql@16/bin/initdb /usr/local/opt/postgresql@16/bin/initdb /usr/lib/postgresql/*/bin/initdb 2>/dev/null | head -1)")}"
[ -x "$PG_BIN/initdb" ] || die "PostgreSQL 16 not found (macOS: brew install postgresql@16), or set PG_BIN to its bin directory"
port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
port_free "$PG_PORT" || die "port $PG_PORT is in use; set IAPI_SMOKE_PG_PORT"
port_free "$PORT" || die "port $PORT is in use; set IAPI_SMOKE_PORT"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/iapi-smoke.XXXXXX")"
LOG="$WORK/smoke.log"
SERVER_PID=""
cleanup() {
  # The planner's one line per model call (fixed words, step times and the
  # end reason; no request, answer, token or path) is the safe part of the
  # server log, so it is shown even when the directory is deleted.
  if [ -f "$WORK/server.log" ] && grep -q 'codex planner:' "$WORK/server.log"; then
    echo "## planner calls (step times in ms, end reason)" >&2
    grep -o 'codex planner: .*' "$WORK/server.log" >&2 || true
  fi
  [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null && wait "$SERVER_PID" 2>/dev/null || true
  if [ -d "$WORK/pg/data" ]; then
    "$PG_BIN/pg_ctl" -D "$WORK/pg/data" -m fast stop >/dev/null 2>&1 || true
  fi
  if [ "${IAPI_SMOKE_KEEP:-0}" = 1 ]; then echo "kept $WORK"; else rm -rf "$WORK"; fi
}
trap cleanup EXIT
say() { printf '%s\n' "$*" | tee -a "$LOG"; }

say "## 1. Throwaway PostgreSQL on 127.0.0.1:$PG_PORT ($WORK/pg)"
PG_OUT=$(IAPI_PG_DIR="$WORK/pg" IAPI_PG_PORT="$PG_PORT" PG_BIN="$PG_BIN" "$ROOT/scripts/local-postgres.sh")
export PGPASSFILE="$WORK/pg/pgpass"
DB_URL=$(printf '%s\n' "$PG_OUT" | sed -n 's/^export IAPI_DATABASE_URL=//p')
[ -n "$DB_URL" ] || die "local-postgres.sh did not print a database URL"

say "## 2. Build and start the server (planner: $PLANNER, 127.0.0.1:$PORT)"
BIN="${IAPI_BIN:-$WORK/intelligent-api}"
if [ -z "${IAPI_BIN:-}" ]; then (cd "$ROOT" && go build -o "$BIN" ./cmd/intelligent-api); fi
SERVER_ARGS=(-planner "$PLANNER" -codex-bin "$CODEX" -listen "127.0.0.1:$PORT" -token-file "$WORK/admin-token")
[ -n "${IAPI_SMOKE_PLANNER_TIMEOUT:-}" ] && SERVER_ARGS+=(-planner-timeout "$IAPI_SMOKE_PLANNER_TIMEOUT")
IAPI_DATABASE_URL="$DB_URL" "$BIN" "${SERVER_ARGS[@]}" >"$WORK/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do curl -fsS "$URL/healthz" >/dev/null 2>&1 && break; sleep 0.2; done
curl -fsS "$URL/healthz" >/dev/null 2>&1 || { cat "$WORK/server.log" >&2; die "server did not start"; }
TOKEN=$(cat "$WORK/admin-token")   # never printed

# call METHOD PATH [JSON] [admin] -> sets BODY and CODE, logs both (not the token)
call() {
  local m=$1 p=$2 d=${3:-} a=${4:-} cmd
  cmd="curl -X $m $URL$p"
  [ -n "$d" ] && cmd="$cmd -d '$d'"
  say "\$ $cmd"
  local args=(-sS -X "$m" "$URL$p" -H 'Content-Type: application/json' -o "$WORK/body" -w '%{http_code}')
  [ -n "$a" ] && args+=(-H "Authorization: Bearer $TOKEN")
  [ -n "$d" ] && args+=(-d "$d")
  CODE=$(curl "${args[@]}") || die "curl failed for $m $p"
  BODY=$(cat "$WORK/body")
  say "$BODY"
  say "[HTTP $CODE]"
}
expect() { [ "$CODE" = "$1" ] || die "$2: expected HTTP $1, got $CODE"; }
field() { printf '%s\n' "$BODY" | sed -n "s/^  \"$1\": \"*\([^\",]*\)\"*,*\$/\1/p" | head -1; }
nested() { printf '%s\n' "$BODY" | sed -n "s/^ *\"$1\": \"*\([^\",]*\)\"*,*\$/\1/p" | head -1; }

call GET /healthz
expect 200 "health"
grep -o '"planner": "[^"]*"' "$WORK/body" | tee -a "$LOG"

if [ "$PLANNER" = codex ]; then
  ASK1='Create a resource named notes with two fields: title (short string, required) and body (long text, optional).'
  ASK2='Add one optional integer field named priority with default 0 to the existing notes resource.'
else
  ASK1='create notes with title!, body:text'
  ASK2='make notes api with title, body:text, priority:int=0'
fi

say "## 3. Request 1: the planner proposes; nothing is created yet"
call POST /v1/requests "{\"request\":\"$ASK1\"}" admin
[ "$CODE" = 503 ] && die "planner gave no proposal for request 1 (see the planner line below; nothing was stored; for not signed in: codex login, Sign in with ChatGPT)"
expect 201 "request 1"
[ "$(field resource)" = notes ] || die "proposal is for '$(field resource)', not notes (model output differed; see $LOG)"
[ "$(field kind)" = create ] && [ "$(field status)" = needs_confirmation ] || die "request 1 is not a pending create"
P1=$(field id)
call GET /api/notes
expect 404 "no table before apply"

say "## 4. Separate apply, then one row"
call POST "/v1/proposals/$P1/apply" '' admin
expect 200 "apply 1"
call POST /api/notes '{"title":"smoke row v1","body":"synthetic"}'
expect 201 "insert v1 row"
call GET "/v1/resources/notes/fingerprint?version=1" '' admin
expect 200 "fingerprint before"
FP_BEFORE=$(nested md5)

say "## 5. Request 2 extends the same API (no new endpoint), then apply"
call POST /v1/requests "{\"request\":\"$ASK2\"}" admin
# No automatic retry: a 503 stores nothing, so the operator can run the
# smoke again (or, on a real server, send the same request again).
[ "$CODE" = 503 ] && die "planner gave no proposal for request 2 (see the planner line below; nothing was stored or applied)"
expect 201 "request 2"
[ "$(field resource)" = notes ] && [ "$(field kind)" = extend ] && [ "$(field reused_existing)" = true ] \
  || die "request 2 did not extend notes (kind=$(field kind), reused=$(field reused_existing))"
P2=$(field id)
call POST "/v1/proposals/$P2/apply" '' admin
expect 200 "apply 2"
call GET "/v1/resources/notes/fingerprint?version=1" '' admin
[ "$(nested md5)" = "$FP_BEFORE" ] || die "extend changed v1 data"
call POST /api/notes '{"title":"smoke row v2","priority":3}'
expect 201 "insert v2 row"

say "## 6. Restore to v1 (the snapshot taken when v2 was applied)"
say "## first call only reports what would be lost, then confirm"
call POST /v1/resources/notes/restore '{"to_version":1}' admin
expect 409 "restore check"
[ "$(nested rows_lost)" = 1 ] || die "restore check should report the 1 row written under v2"
CT=$(nested confirm_token)
[ -n "$CT" ] || die "no confirm token"
call POST /v1/resources/notes/restore "{\"to_version\":1,\"confirm_token\":\"$CT\"}" admin
expect 200 "restore"
call GET "/v1/resources/notes/fingerprint?version=1" '' admin
[ "$(nested md5)" = "$FP_BEFORE" ] || die "restored v1 data differs"
call GET /api/notes
expect 200 "list after restore"
case "$BODY" in *'smoke row v1'*) ;; *) die "v1 row missing after restore" ;; esac
case "$BODY" in *'smoke row v2'*|*priority*) die "v2 row or column still present after restore" ;; esac

grep -q "$TOKEN" "$LOG" && die "admin token leaked into the transcript"
say "## SMOKE PASS (planner: $PLANNER)"
