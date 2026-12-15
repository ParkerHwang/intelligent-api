#!/usr/bin/env bash
# HTTP walkthrough of the first demo against a running server on a FRESH
# database. Prints every command and its full response.
#   IAPI_URL   default http://127.0.0.1:8787
#   IAPI_TOKEN default: read from ~/.intelligent-api/admin-token
set -uo pipefail
URL="${IAPI_URL:-http://127.0.0.1:8787}"
TOKEN="${IAPI_TOKEN:-$(cat "$HOME/.intelligent-api/admin-token")}"
AUTH="Authorization: Bearer $TOKEN"

step() { printf '\n## %s\n' "$*"; }
run() { # method path [json] [admin]
  local m=$1 p=$2 d=${3:-} a=${4:-}
  printf '$ curl -X %s %s%s%s\n' "$m" "$URL" "$p" "${d:+ -d '$d'}"
  local args=(-sS -X "$m" "$URL$p" -H 'Content-Type: application/json' -w '\n[HTTP %{http_code}]\n')
  [ -n "$a" ] && args+=(-H "$AUTH")
  [ -n "$d" ] && args+=(-d "$d")
  OUT=$(curl "${args[@]}"); echo "$OUT"
}
pid() { echo "$OUT" | sed -n 's/^  "id": \([0-9]*\),*$/\1/p' | head -1; }
ctok() { echo "$OUT" | sed -n 's/^ *"confirm_token": "\([0-9a-f]*\)",*$/\1/p' | head -1; }

step "0. Health (which planner is active)"
run GET /healthz

step "1. First request from local Codex: make an API"
run POST /v1/requests '{"request":"create notes with title!, body:text"}' admin
P1=$(pid)
run POST "/v1/proposals/$P1/apply" '' admin
run POST /api/notes '{"title":"buy milk","body":"2L"}'
run POST /api/notes '{"title":"call mom"}'
run POST /api/notes '{"title":"ship demo","body":"draft PR"}'
run POST /api/notes '{"title":"x","color":"red"}'
run GET "/v1/resources/notes/fingerprint?version=1" '' admin

step "2. Second request describes notes again: server reuses and extends the contract"
run POST /v1/requests '{"request":"make notes api with title, body:text, priority:int=0"}' admin
P2=$(pid)
run POST "/v1/proposals/$P2/apply" '' admin
run GET "/v1/resources/notes/fingerprint?version=1" '' admin
run POST /api/notes '{"title":"v1 client still works"}'
run POST /api/notes '{"title":"v2 client","priority":3}'
run GET /api/notes
run GET /v1/contracts '' admin

step "3. A breaking change is blocked by policy"
run POST /v1/requests '{"request":"add title:int to notes"}' admin

step "4. Restore to v1: first call only reports what would be lost (409 + confirm_token)"
run POST /v1/resources/notes/restore '{"to_version":1}' admin
T1=$(ctok)
step "4b. A write after the check makes that token stale (409 again, new token)"
run POST /api/notes '{"title":"late write","priority":9}'
run POST /v1/resources/notes/restore "{\"to_version\":1,\"confirm_token\":\"$T1\"}" admin
T2=$(ctok)
step "4c. Confirm with the fresh token"
run POST /v1/resources/notes/restore "{\"to_version\":1,\"confirm_token\":\"$T2\"}" admin
run GET /api/notes
run GET "/v1/resources/notes/fingerprint?version=1" '' admin

step "5. Undo the restore (back to v2 from the snapshot the restore saved)"
run POST /v1/resources/notes/restore '{"to_version":2}' admin
run GET /api/notes

step "6. Control plane without the admin token"
run GET /v1/contracts
