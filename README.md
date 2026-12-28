# intelligent-api

A personal backend server you run on your own computer (Mac mini or a VM).
Your local Codex, or an AI agent, asks it for backend APIs. The hard part is
that the requester is a model: so the server only **proposes** each API
change, and the data is **kept safe when a request fails halfway or two
requests race** (each change is one transaction; changing an existing API
snapshots it first). Through the Python agent layer, a **person approves**
each change before it is applied, an approval applies at most once, and only
the exact content that was approved (Go checks its hash under a row lock).
The Go admin API itself, for the owner, can still apply a proposal directly.

Checked on 2026-12-28 in CI and a Linux container (Go + PostgreSQL 16 for
real; the model's answers in the agent tests are **scripted**, no real model
called): all Go tests, the agent tests (80 on main 57f68da), a 54-check
scenario bench against the real server, and 5,027 orderings of concurrent
approvals checked against a simulated Go server.

The free check, no model and no account, on a machine with Go and the
PostgreSQL 16 server binaries (`initdb`, `pg_ctl`); run it as a normal user:

```sh
IAPI_SMOKE_PLANNER=mock scripts/smoke.sh   # throwaway DB: create, extend, restore; ends with "SMOKE PASS"
```

> **Status: first local demo.** One person, one project, loopback only
> (127.0.0.1 / ::1). The server-side AI is a **mock** (see below). Not for real data.

## Agent layer (Python, added 2026-12-28)

[`agent/`](agent/README.md) puts a tool-calling agent in front of the Go
server: FastAPI, the Anthropic Messages API or OpenAI Responses API, four
tools with role checks and strict argument validation, an MCP front door
for local coding agents, and an owner's approval before the Go server
applies anything. Tests and the bench use a
scripted model behind the real SDK clients; measured results are in
[docs/agent-layer.md](docs/agent-layer.md).

## What the first demo shows

1. **One request proposes one API; a separate apply makes it.**
   `create notes with title!, body:text` becomes a pending proposal for
   contract `notes` v1; after `POST /v1/proposals/{id}/apply` it opens
   `POST/GET /api/notes`.
2. **A second request extends the same contract.** Asking for notes again with
   a new `priority` field is answered with *"notes already exists (v1). Extend
   it to v2 instead of making a new endpoint?"*. After apply, the path stays
   `/api/notes`, existing rows get the default, and v1 clients still work.
3. **DB change, failure and restore on sample data.**
   - Every change runs in one PostgreSQL transaction, with a snapshot first.
     A failure mid-change (tested with an injected fault) leaves schema,
     contract and rows exactly as they were.
   - Breaking changes (type change, removal, new required field without a
     default) are blocked by the Go server, whatever the planner says.
   - `restore` puts a resource back to an earlier version from its snapshot.
     The first call only reports what would be lost (rows written since the
     snapshot, and values living only in columns the old version lacks) and
     returns a `confirm_token`. The token is tied to that exact state: any
     write in between makes it stale. Restore snapshots the current state
     first, so it can be undone.
   - Apply/Restore take an exclusive per-resource lock; data reads and writes
     take the shared one and read the contract under it, so nothing slips in
     between the check, the snapshot and the DROP.

## What is real and what is mocked

| Part | In this demo |
|---|---|
| Contract rules, reuse detection, DDL, snapshots, restore | **Real** Go + PostgreSQL 16, covered by tests |
| HTTP control plane (`/v1`) and data plane (`/api`) | **Real**, loopback only (`/api` has no auth), admin token for `/v1` |
| Turning a request into a contract (default) | **MOCKED**: `MockPlanner` is a fixed text parser, no model, no network |
| `-planner codex`: your own `codex app-server` | **Real client code**, tested here against a **TEST DOUBLE** (`internal/fakeappserver`) and against the real Codex 0.177.4 app-server *signed out* (protocol, sign-in check, tool lockdown). On the owner's Mac mini (Codex 0.178.0-alpha.5, own sign-in, reported by Krispy) the lockdown and signed-out checks pass, one real proposal succeeded, and the **full smoke with a real model passed 1 of 2 runs**: the other stopped at the second call with HTTP 503 after about 2 minutes, storing nothing (cause not confirmed). See [Preview limits](docs/app-server-planner.md#preview-limits) |
| App-user auth on `/api` | **Not built** (anyone who can reach the port can read/write) |
| Public exposure, tunnels, deploy | **Not built**, on purpose |

### How `-planner codex` works

- It starts `codex app-server` as a child process (JSON-RPC over stdio) and
  uses whatever sign-in you already made with `codex login`. It never reads,
  copies or passes a token or auth file; it only asks `account/read` whether
  a ChatGPT account is signed in, and stops there if not (HTTP 503).
- **Your personal tools are off before the session exists.** A first,
  thread-less app-server process only reads the feature list and the MCP
  server names (it starts no MCP server and runs no hook). The proposal
  process is then started with `--disable` for hooks, plugins, apps, the
  shell, browser, computer-use, image, memory and sub-agent features this
  Codex build has, `web_search="disabled"`, and
  `mcp_servers.<name>.enabled=false` for every MCP server you configured.
  Before any turn, the planner checks the thread reports every MCP server
  `disabled` with no tools, no hooks, no apps and no enabled plugin. If a
  switch is missing in your Codex build, or anything still shows up, it stops
  with no proposal (`lockdown_unavailable` / `user_tool_still_enabled`).
- The app-server gets an allowlisted environment only (PATH, HOME,
  CODEX_HOME, locale, temp dirs, proxy and CA settings). Database URLs, the
  admin token, `PG*`, `IAPI_*` and anything named like a token, secret,
  password or API key are never passed. Its stderr is discarded.
- The turn runs in an empty temp directory with a read-only sandbox, no
  approvals, an ephemeral thread and an output JSON Schema, so the model can
  only return one proposal object: `{action, resource, fields[]}`.
- Anything else means **no proposal**: signed out or API-key account, the
  app-server asking the client for approval or input, any tool starting
  (command, file change, MCP, web search, sub-agent; the turn is interrupted
  as soon as it starts), a failed or timed-out turn, a crash, or an answer
  that is not exactly one schema-valid object (unknown or duplicate keys,
  a missing `default`, more than 40 fields, a default over 200 characters,
  or anything after the object). Nothing is stored, and the HTTP answer is a
  fixed 503 message: never app-server or model text.
- **No automatic retry.** After a 503 the same request can be sent again,
  since nothing was stored. One request takes at most `-planner-timeout`
  (default 2m, 30s to 10m) for both processes and the model turn.
- Every call writes one `codex planner:` log line with each step's time and
  the fixed end reason, never the request or the answer
  ([format](docs/app-server-planner.md#planner-call-log-one-line-per-model-call)).
- A valid answer is stored as a pending proposal only. The Go policy and your
  apply call still decide whether anything changes.

### Verify a real sign-in on the Mac mini (owner only)

Nothing below copies credentials. Step 3 makes one model call on your plan.

```sh
codex login status        # expect: Logged in using ChatGPT (else: codex login, Sign in with ChatGPT)
git checkout main && git pull   # the planner is merged; no separate branch
# 1. Protocol and lockdown checks against your Codex build (throwaway signed-out
#    CODEX_HOME with a canary MCP server and hooks; loopback stand-in model; no model call):
IAPI_CODEX_BIN="$(command -v codex)" go test -count=1 ./internal/planner -run 'RealAppServer(SignedOut|Lockdown)' -v
# 2. All tests that need no database:
go test -count=1 ./internal/planner ./internal/api ./internal/contract
# 3. One live proposal with your own sign-in (prints the proposal):
IAPI_CODEX_BIN="$(command -v codex)" IAPI_CODEX_LIVE=1 go test -count=1 ./internal/planner -run RealAppServerLive -v
```

If `codex` is not on PATH, point `IAPI_CODEX_BIN` at the Codex binary you
already use. Krispy ran all three steps on the Mac mini at `e15e5f0`
(Codex 0.178.0-alpha.5): all pass, and step 3 returned `define` `notes` with
2 fields, with no auth file copied and no new login.

### Smoke test of the whole path (fresh install, owner only)

`scripts/smoke.sh` starts a throwaway PostgreSQL and the server in one temp
directory, then runs: real model proposal, separate apply, add a row, a
second request that extends the same API, apply, restore to v1 with the
409 confirm step, and checks the v1 data is byte-identical. It stops both
and deletes the directory at the end. Two model calls on your plan.
Prerequisites (OS, ports, downloads) and what it does not do are in
[docs/smoke.md](docs/smoke.md).

```sh
scripts/smoke.sh                            # planner: your signed-in codex app-server
IAPI_SMOKE_PLANNER=mock scripts/smoke.sh    # same steps without a model
```

## Run it

Needs Go 1.25+ and PostgreSQL 16 binaries (`initdb`, `pg_ctl`, `psql`).

```sh
eval "$(./scripts/local-postgres.sh | grep ^export)"  # throwaway DB in ./.iapi-pg, synthetic data only
# sets PGPASSFILE (0600) and IAPI_DATABASE_URL / IAPI_TEST_DATABASE_URL as role iapi_app
go run ./cmd/intelligent-api                      # listens on 127.0.0.1:8787, writes ~/.intelligent-api/admin-token (0600)
./scripts/demo.sh                                 # in another shell: full HTTP walkthrough
```

Tests (the DB test wipes only a database whose name ends in `_test`):

```sh
IAPI_REQUIRE_DB=1 go test -count=1 -v ./...   # IAPI_REQUIRE_DB=1: DB tests fail instead of skip
```

## Layout

- `internal/contract` — the interface format and the v1 change policy
- `internal/planner` — planner seam: `MockPlanner` (mock) and `AppServerPlanner` (your own `codex app-server`)
- `internal/fakeappserver` — **test double** for `codex app-server`, used only by tests
- `internal/engine` — proposals, transactional apply, snapshots, restore, data plane
- `internal/api` — HTTP handlers
- `cmd/intelligent-api` — server binary (loopback listen only; refuses a superuser/createdb/createrole/bypassrls DB role)
- `docs/first-demo.md` — evidence from the run this PR was built on
- `agent/` — Python agent layer (FastAPI, tool calling, roles, approvals); `docs/agent-layer.md` — its design and bench results
