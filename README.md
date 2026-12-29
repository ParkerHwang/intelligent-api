# intelligent-api

A personal backend you run on your own computer (a Mac mini or a VM). Your
AI agent, for example your local Codex, asks it for backend APIs. The agent
can only **propose**: a new API, or an extension of one you already have.
**You look at the change and approve it**, and only then the server changes
the database, in one transaction. A change that fails halfway leaves nothing
half done, and an API you extended can be restored to its earlier version.

> **Status: first local preview.** One person, one project, loopback only
> (127.0.0.1 / ::1). The `/api` endpoints have no app-user auth yet. Not for real data.

## What you get

- **Four tools for your agent, over MCP:** list and read your APIs, propose a
  change, ask for it to be applied. No tool applies anything, for any role.
- **You approve each change.** You see the fields, types and defaults first;
  approving applies exactly that content, and only once.
- **Reuse instead of copies.** Asking for new fields on an API that already
  exists extends it (v1 to v2, same path, v1 clients keep working); asking
  again for fields it already has changes nothing; breaking changes are refused.
- **Safe changes.** Each change is one transaction. Extending an API takes a
  snapshot first, so `restore` can go back to the earlier version; if that
  would lose data, it first tells you what and waits for your confirmation.

## Quick start

Needs Go 1.25+, the PostgreSQL 16 server binaries (`initdb`, `pg_ctl`,
`psql`) and Python 3.11+. Run it as a normal user, not root.

**1. Start a throwaway database and the server** (terminal 1):

```sh
git clone https://github.com/ParkerHwang/intelligent-api && cd intelligent-api
eval "$(./scripts/local-postgres.sh | grep ^export)"   # synthetic data only, kept in ./.iapi-pg
go run ./cmd/intelligent-api    # 127.0.0.1:8787; writes ~/.intelligent-api/admin-token (0600)
```

Wait until it prints `listening on http://127.0.0.1:8787`: step 2 reads the
admin token that the server writes when it starts.

**2. Install the agent layer and make your owner key** (terminal 2, in the same
`intelligent-api` folder). No model SDK and no model key are needed.

```sh
cd agent && python3 -m venv .venv && . .venv/bin/activate && pip install -e .
iapi-agent add-user me owner
```

**Save the key it prints now**, for example in your password manager. It
starts with `iak_`, it is shown once, and you need it each time you approve a
change. If you lose it, `iapi-agent new-key me` replaces it.

Then make a key for your agent and start the approval server:

```sh
iapi-agent add-user codex editor   # prints the key for your agent
command -v iapi-agent              # the full path, for step 3
iapi-agent serve                   # the approval server on 127.0.0.1:8790; leave it running
```

**3. Connect Codex.** Add this to `~/.codex/config.toml`, with the path from
step 2 and the `codex` key (another MCP client takes the same command, args
and env):

```toml
[mcp_servers.intelligent-api]
command = "/full/path/to/agent/.venv/bin/iapi-agent"
args = ["mcp"]
env = { IAPI_AGENT_KEY = "paste-the-codex-key" }
```

If you run Codex without a prompt (`codex exec`), it cannot ask you to allow
each tool call, and with Codex 0.180.0-alpha.5.1 it cancelled every call to
this server. To let `codex exec` call these four tools, add this line under
`[mcp_servers.intelligent-api]`, for this server only:

```toml
default_tools_approval_mode = "approve"
```

That lets Codex call the tools without asking you. It does not approve any
change to your API: the tools can only propose a change and add it to the
approval list, and only you apply it, in step 6.

**4. Ask for an API.** In Codex: *"Use intelligent-api to make a notes API
with a required title and a text body."* The agent should call
`propose_change`, then `request_apply` with the proposal's id; the first
only proposes, the second adds the proposal to your approval list on this
computer. Nothing has changed yet.

**5. Look at the change** (terminal 3). The approval shows the resource, the
fields with their types and defaults, and whether it is new or an extension:

```sh
KEY='paste-your-owner-key'
curl -s 127.0.0.1:8790/agent/approvals -H "Authorization: Bearer $KEY"
```

If the list is empty (`[]`), the agent stopped after `propose_change`, and
nothing is waiting for you yet. Ask it to call `request_apply` for that
proposal; the `next_step` in its `propose_change` result names the id.

**6. Approve it, then use the new API.** In the list, find the approval with
`"status":"pending"` whose `change.proposed` is the change you just read, and
approve that id. Later approvals have other ids, so do not reuse an old one.

```sh
ID='the id you checked'
curl -s -X POST "127.0.0.1:8790/agent/approvals/$ID/approve" -H "Authorization: Bearer $KEY"
curl -s -X POST 127.0.0.1:8787/api/notes -H 'Content-Type: application/json' -d '{"title":"first note"}'
curl -s 127.0.0.1:8787/api/notes
```

Or let one command do steps 5 and 6: `iapi-agent approve` asks for your owner
key (the `iak_...` key from step 2, not a password), shows each waiting change, and applies one only when you type `yes`.

Ask Codex again later, for example *"add a done flag to notes"*, and the
proposal is an extension of `notes` (v2), with its own approval id, for you
to look at and approve the same way. More on the agent layer, its roles and endpoints:
[agent/README.md](agent/README.md). How it is tested: [docs/testing.md](docs/testing.md).

### Use it in the ChatGPT desktop app, in Codex mode (plugin)

The plugin in `plugins/intelligent-api` replaces step 3: no config file to
edit and no key to paste. The app, the server and the database are on **one
computer**.

1. Do step 1 above, then in terminal 2:

   ```sh
   cd agent && python3 -m venv .venv && . .venv/bin/activate && pip install -e .
   iapi-agent add-user me owner
   ```

   **Save the key it prints before you go on**, for example in your password
   manager. This is your owner key: it starts with `iak_`, it is shown once, and
   point 4 asks for it.

   ```sh
   iapi-agent connect-plugin          # makes the plugin its own key, which cannot approve
   iapi-agent serve                   # leave it running
   ```

2. Install the plugin, in the `intelligent-api` folder:

   ```sh
   codex plugin marketplace add "$PWD"
   codex plugin add intelligent-api@intelligent-api
   ```

   The desktop app and the Codex CLI share this setup; restart the app
   afterwards. If Terminal says `command not found: codex`, the ChatGPT app for
   Mac brings its own copy. Run this once in the same window, then the two
   lines again:

   ```sh
   alias codex=/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex
   ```

   If that file is not there either, open the `intelligent-api` folder
   as a project in the app, restart it, and install **intelligent-api** from
   its plugin list.
3. **Switch the app to Codex mode**, start a new chat and ask: *"Make a notes
   API"* or *"메모 API 만들어줘"*. Do not ask in ChatGPT mode: there the model
   built its own server instead (see "Where it works" below). If a chat in Codex
   mode does not use the plugin, start one from the plugin's page in the app,
   which picks it for you. The app may ask you to allow a tool call: that lets it
   propose a change, not apply it.
4. Look at the change and approve it, in Terminal:

   ```sh
   ~/.intelligent-api/bin/iapi-agent approve
   ```

   It asks for the owner key you saved in point 1. That is not your
   computer's password or your ChatGPT password. Approving is never done in the
   chat, and your owner key does not belong there. Lost it? This makes a new
   one, and the old one stops working at once:

   ```sh
   ~/.intelligent-api/bin/iapi-agent new-key me
   ```

If something is not running, the plugin's answer names it (the database, the
server, the approval server, or a missing connection) and what to do next.

**Start it again after a restart.** Terminal 1, in the `intelligent-api`
folder; then terminal 2, anywhere:

```sh
eval "$(./scripts/local-postgres.sh | grep ^export)" && go run ./cmd/intelligent-api
~/.intelligent-api/bin/iapi-agent serve
```

After `git pull`, run `codex plugin add intelligent-api@intelligent-api`
again and restart the app: it uses its own copy of the plugin, so without this
line it keeps the old one (`command not found: codex`? See point 2). To take it out:
`iapi-agent disconnect-plugin` (its key stops working at once; your APIs and
data stay), then `codex plugin remove intelligent-api@intelligent-api`.

**The server on another of your computers (preview).** Run `iapi-agent share` on
the computer with the server and paste the line it prints into a chat here. A
window asks you to confirm. No account and no port to open; you still approve on the computer
with the server, and its `/api` still answers only there. What is encrypted, who sees what and what is not tested yet:
[agent/README.md](agent/README.md#two-computers).

**Where it works.** This first version is for **Codex mode** of the ChatGPT
desktop app. Checked on a Mac mini (GPT-6.3 Astra High, full access on, one run
each): with the plugin picked, it made a notes API, extended it with a due
date, saved and read notes through the local API, said so when the server was
off, and refused to approve a change itself; the owner approved both changes in
Terminal. Without picking the plugin, it listed the APIs, and a second request
for a notes API reused the existing one.

**In ChatGPT mode it did not work.** The same request in three chats, plugin not
picked, never used the plugin: the model started to build a separate server
instead. The model there said it saw neither the plugin's skills nor its tools.
OpenAI's docs name the Codex CLI and Codex in the desktop app as clients for
plugins from a repository like this one, and do not say whether ChatGPT mode
loads them. ChatGPT on the web or a phone cannot reach a program on your
computer at all.

In CI, the official Codex CLI, signed out, installs the plugin and lists its
four tools. How it finds the program and the key:
[agent/README.md](agent/README.md#the-chatgpt-and-codex-plugin).

### Without an agent

To try the whole server path with no agent and no account:

```sh
IAPI_SMOKE_PLANNER=mock scripts/smoke.sh   # throwaway DB: create, extend, restore; ends with "SMOKE PASS"
```

## What the server guarantees

The Go server is the authority, whoever sends the request: the agent layer
above, or the owner calling the Go admin API (`/v1`) directly.

1. **One request proposes one API; a separate apply makes it.**
   `create notes with title!, body:text` becomes a pending proposal for
   contract `notes` v1; after `POST /v1/proposals/{id}/apply` it opens
   `POST/GET /api/notes`.
2. **A second request extends the same contract.** Asking for notes again with
   a new `priority` field is answered with *"notes already exists (v1). Extend
   it to v2 instead of making a new endpoint?"*. After apply, the path stays
   `/api/notes`, existing rows get the default, and v1 clients still work.
3. **DB change, failure and restore on sample data.**
   - Every change runs in one PostgreSQL transaction; extending an existing
     API snapshots it first (a new API has nothing to snapshot). A failure mid-change (tested with an injected fault) leaves schema,
     contract and rows exactly as they were.
   - Breaking changes (type change, removal, new required field without a
     default) are blocked by the Go server, whatever the planner says.
   - `restore` puts a resource back to an earlier version from its snapshot.
     If anything would be lost (rows written since the snapshot, or values
     living only in columns the old version lacks), the first call only
     reports it and returns a `confirm_token`, which a second call must send;
     with nothing to lose, the first call restores at once. The token is tied to that exact state: any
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
| Proposals from your agent over MCP (`POST /v1/proposals`, structured fields) | **Real**: no planner and no model on the server |
| Turning a plain-text request into a contract on the server (`POST /v1/requests`, default) | **MOCKED**: `MockPlanner` is a fixed text parser, no model, no network |
| `-planner codex`: your own `codex app-server` | **Real client code**, tested here against a **TEST DOUBLE** (`internal/fakeappserver`) and against the real Codex 0.177.4 app-server *signed out* (protocol, sign-in check, tool lockdown). In signed-in runs on the owner's Mac mini (Codex 0.178.0-alpha.5, own sign-in) the lockdown and signed-out checks pass, one real proposal succeeded, and the **full smoke with a real model passed 1 of 2 runs**: the other stopped at the second call with HTTP 503 after about 2 minutes, storing nothing (cause not confirmed). See [Preview limits](docs/app-server-planner.md#preview-limits) |
| App-user auth on `/api` | **Not built** (anyone who can reach the port can read/write) |
| Your agent on one computer, the server on another (`iapi-agent share` / `link`) | **Real**, preview: the four agent tools only, encrypted end to end. Run once between a Linux server on the internet and a Mac. `/api` still answers only on the server's computer |
| Public exposure, deploy | **Not built**, on purpose |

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
already use. In a signed-in run on the owner's Mac mini at `e15e5f0`
(Codex 0.178.0-alpha.5) all three steps passed, and step 3 returned `define` `notes` with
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

## Run the Go server alone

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
- `docs/first-demo.md` — evidence from the first demo run
- `docs/testing.md` — how each part is tested, and the current counts
- `plugins/intelligent-api` — the ChatGPT and Codex plugin (listed in `.agents/plugins/marketplace.json`)
- `agent/` — agent layer: MCP tools, roles, approvals, optional model loop; `docs/agent-layer.md` — its design and bench results
