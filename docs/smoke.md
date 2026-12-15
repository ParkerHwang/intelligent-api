# Smoke test: whole path on a fresh install

`scripts/smoke.sh` checks, end to end, that one person's server on one
computer can do the first-demo story with a real model:

1. Start a throwaway PostgreSQL (loopback, plain role `iapi_app`) and the
   server, both inside one new temp directory.
2. Request 1 in plain words. The planner (your signed-in `codex app-server`)
   proposes `notes` with `title` and `body`. Nothing is created yet
   (`GET /api/notes` is 404).
3. Apply the proposal in a **separate** call, then add one row.
4. Request 2 adds an optional `priority` field. It must come back as
   `kind: extend`, `reused_existing: true` for the same `notes` API, not a
   new endpoint. Apply it. The v1 data fingerprint must not change. Add a row
   that uses `priority`.
5. Restore to v1. The first call must answer 409 and report the one row
   written under v2 (`rows_lost: 1`) with a confirm token; the confirmed call
   restores. The v1 fingerprint must equal the one taken before request 2,
   and `priority` and the v2 row must be gone (they stay in the saved v2
   snapshot).
6. Stop the server and PostgreSQL and delete the temp directory.

Any unexpected HTTP code or value stops the script with `SMOKE FAIL` and a
non-zero exit. Exit 0 and `SMOKE PASS` mean every check passed.

## Prerequisites

| | |
|---|---|
| OS | macOS on Apple silicon (the Mac mini) or Linux. Run as your normal user, **not root** (`initdb` refuses root) |
| Ports | 127.0.0.1:55433 (PostgreSQL) and 127.0.0.1:8788 (server), loopback only. Change with `IAPI_SMOKE_PG_PORT` / `IAPI_SMOKE_PORT`. The script stops if a port is in use |
| Go | 1.25 or newer (the Mac mini has 1.27.1). The first build downloads the Go modules in `go.sum` (pgx and its deps) from proxy.golang.org. Or pass a prebuilt binary with `IAPI_BIN` |
| PostgreSQL | 16 binaries: `initdb`, `pg_ctl`, `psql`. Not on the Mac mini yet. Installing it is the owner's choice, for example `brew install postgresql@16` (Homebrew download; it is not added as a service by that command). Found on PATH or in the Homebrew/Ubuntu default folders, or set `PG_BIN` |
| Codex | the Codex you already use, signed in with ChatGPT (`codex login status`). Set `IAPI_CODEX_BIN` if it is not on PATH. The script reads no auth file and copies nothing; the app-server uses its own sign-in |
| Network | two model calls to OpenAI through your own Codex sign-in, on your plan. Nothing else leaves the computer. Not needed with `IAPI_SMOKE_PLANNER=mock` |
| Other | `curl`, `bash` (both come with macOS) |

## Run

```sh
git fetch origin codex/app-server-planner && git checkout FETCH_HEAD
scripts/smoke.sh                           # real planner
IAPI_SMOKE_PLANNER=mock scripts/smoke.sh   # same steps, fixed parser, no model
IAPI_SMOKE_KEEP=1 scripts/smoke.sh         # keep $WORK (smoke.log, server.log) to inspect
IAPI_SMOKE_PLANNER_TIMEOUT=4m scripts/smoke.sh   # longer limit per model call (default 2m)
```

The transcript goes to the terminal and `$WORK/smoke.log`. The admin token
is written only to `$WORK/admin-token` (0600); the script fails if it ever
shows up in the transcript.

A real model may word its answer differently. The script checks only what
matters (resource `notes`, `create` then `extend`, reuse of the same API);
if the model picks another name, it stops with `SMOKE FAIL` and the proposal
in the log, and nothing has been applied.

## Out of scope for this preview

- No always-on service: nothing is installed in launchd or systemd, and the
  PostgreSQL started here is stopped at the end.
- No outside access: both listen on 127.0.0.1 only; no tunnel, domain,
  port forward or public app.
- No existing data is touched: a new cluster in a new temp directory,
  synthetic rows only.
- No credential handling: no token, auth file or password is printed,
  copied or reused.

## Results so far

| Run | Where | Result |
|---|---|---|
| `IAPI_SMOKE_PLANNER=mock` | Linux cloud container, Go 1.27.5, PostgreSQL 16.15, as a non-root user, 2026-12-15 | `SMOKE PASS`, temp directory and both processes gone afterwards |
| real planner, signed out | same container, Codex 0.177.4 with no sign-in | stops at request 1 with the fixed 503 text and `SMOKE FAIL`, prints `codex planner: result=not_signed_in phase=inspect …`, cleans up |
| real planner, signed in, run 1 at `895e40b` | owner's Mac mini, PostgreSQL 16.16, reported by Krispy | request 1, apply and row write pass; **request 2 failed: HTTP 503 after about 2 minutes**, nothing stored or applied. Reason code not kept (log deleted); cause not confirmed |
| real planner, signed in, run 2 at `895e40b` | same, fresh throwaway DB, logs kept, reported by Krispy | **SMOKE PASS**: both model calls, in-place extend, restore to v1, v1 row checked |

So far **1 of 2** real-model runs passed. Each run now ends with the
planner's `codex planner:` lines (step times and end reason), so a failure
shows where the time went.

## When a step answers 503

The script does not retry. A 503 stores nothing, so it is safe to run the
whole smoke again (fresh database). Read the `codex planner:` line it printed
first: `timed_out` in `phase=turn` with no `stream_retries` means the model
turn used up the limit; try again, or set `IAPI_SMOKE_PLANNER_TIMEOUT=4m`.
`not_signed_in`, `lockdown_unavailable` and `user_tool_still_enabled` will
not change on a second try.
