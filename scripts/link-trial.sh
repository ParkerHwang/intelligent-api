#!/usr/bin/env bash
# Try linking two computers, with nothing to set up on the one that has the
# server: this one command, in the foreground, starts a throwaway PostgreSQL,
# the server, the approval server and `iapi-agent share`, prints the code for the
# other computer, and stops all of it again. SYNTHETIC DATA ONLY.
#
#   scripts/link-trial.sh                          # for 10 minutes, or until Ctrl-C
#   IAPI_LINK_MINUTES=3 scripts/link-trial.sh      # shorter
#   scripts/link-trial.sh --new-code               # a second run: also print a new code
#
# Everything is in one folder, IAPI_LINK_DIR (default ./.iapi-link), and stays
# there: a later run has the same data and the same links, so the other computer
# connects again without a code. Your ~/.intelligent-api is not used. Delete the
# folder to forget it all.
#
# Needs Go, the PostgreSQL 16 binaries and iapi-agent (on PATH or in agent/.venv).
# No root, no service, no Unix sockets, no open port: 127.0.0.1 only, and the link
# itself goes out from here (agent/README.md, "Two computers").
# Optional: IAPI_LINK_PG_PORT (55434), IAPI_LINK_PORT (8789), IAPI_LINK_APPROVAL_PORT
# (8791), IAPI_BIN (prebuilt server binary).
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MINUTES="${IAPI_LINK_MINUTES:-10}"
PG_PORT="${IAPI_LINK_PG_PORT:-55434}"
PORT="${IAPI_LINK_PORT:-8789}"
APPROVAL_PORT="${IAPI_LINK_APPROVAL_PORT:-8791}"
mkdir -p "${IAPI_LINK_DIR:-$PWD/.iapi-link}"
DIR="$(cd "${IAPI_LINK_DIR:-$PWD/.iapi-link}" && pwd)"

die() { echo "link-trial: $*" >&2; exit 1; }
[ "$(id -u)" != 0 ] || die "run it as a normal user; PostgreSQL does not start as root"
AGENT="$(command -v iapi-agent || true)"
[ -n "$AGENT" ] || AGENT="$ROOT/agent/.venv/bin/iapi-agent"
[ -x "$AGENT" ] || die "iapi-agent not found: cd agent && python3 -m venv .venv && . .venv/bin/activate && pip install -e ."
[ -n "${IAPI_BIN:-}" ] || command -v go >/dev/null || die "go not found (Go 1.25 or newer)"
port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
for p in "$PG_PORT" "$PORT" "$APPROVAL_PORT"; do
  port_free "$p" || die "port $p is in use; is another trial running?"
done
PG_BIN="${PG_BIN:-$(dirname "$(command -v initdb 2>/dev/null || ls /opt/homebrew/opt/postgresql@16/bin/initdb /usr/local/opt/postgresql@16/bin/initdb /usr/lib/postgresql/*/bin/initdb 2>/dev/null | head -1)")}"
[ -x "$PG_BIN/initdb" ] || die "PostgreSQL 16 not found; set PG_BIN to its bin directory"
export PG_BIN

PIDS=()
cleanup() {
  trap - EXIT INT TERM
  for pid in ${PIDS[@]+"${PIDS[@]}"}; do kill "$pid" 2>/dev/null || true; done
  for pid in ${PIDS[@]+"${PIDS[@]}"}; do wait "$pid" 2>/dev/null || true; done
  [ -d "$DIR/pg/data" ] && "$PG_BIN/pg_ctl" -D "$DIR/pg/data" -m fast stop >/dev/null 2>&1 || true
  echo "everything stopped; data and links are kept in $DIR"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "starting PostgreSQL and the server ..."
PG_OUT=$(IAPI_PG_DIR="$DIR/pg" IAPI_PG_PORT="$PG_PORT" "$ROOT/scripts/local-postgres.sh")
DB_URL=$(printf '%s\n' "$PG_OUT" | sed -n 's/^export IAPI_DATABASE_URL=//p')
[ -n "$DB_URL" ] || die "PostgreSQL did not start; see $DIR/pg/log"
BIN="${IAPI_BIN:-$DIR/intelligent-api}"
[ -n "${IAPI_BIN:-}" ] || (cd "$ROOT" && go build -o "$BIN" ./cmd/intelligent-api)

# From here on, a home of its own: keys, approvals and links of the trial only.
export HOME="$DIR/home"
mkdir -p "$HOME"
for v in $(env | sed -n 's/^\(IAPI_[A-Z_]*\)=.*/\1/p'); do
  case "$v" in IAPI_LINK_RELAY) ;; *) unset "$v" ;; esac
done
export IAPI_URL="http://127.0.0.1:$PORT" IAPI_AGENT_APPROVAL_URL="http://127.0.0.1:$APPROVAL_PORT"

PGPASSFILE="$DIR/pg/pgpass" IAPI_DATABASE_URL="$DB_URL" "$BIN" -listen "127.0.0.1:$PORT" >"$DIR/server.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 50); do port_free "$PORT" || break; sleep 0.2; done
port_free "$PORT" && { cat "$DIR/server.log" >&2; die "the server did not start"; }
"$AGENT" serve --port "$APPROVAL_PORT" >"$DIR/approvals.log" 2>&1 &
PIDS+=($!)

rc=0
"$AGENT" share --minutes "$MINUTES" "$@" & SHARE=$!
PIDS+=("$SHARE")
trap 'rc=130' INT  # Ctrl-C ends share, not this script: the list below still comes
wait "$SHARE" || rc=$?
if [ "$rc" = 130 ]; then kill "$SHARE" 2>/dev/null || true; wait "$SHARE" || true; fi
trap 'exit 130' INT

echo "waiting for the owner's approval here:"
"$(dirname "$(readlink -f "$AGENT")")/python" - "$IAPI_URL" "$HOME/.intelligent-api/agent.db" <<'PY'
import os, sys
from iapi_agent.approvals import Ledger
found = [a for a in Ledger(sys.argv[2], scope=sys.argv[1]).list() if a["status"] == "pending"] if os.path.exists(sys.argv[2]) else []
for a in found:
    print(f"  approval {a['id']}: {a['resource']}, asked by {a['requested_by']}: {a['summary']}")
if not found:
    print("  nothing")
PY
exit "$rc"
