# intelligent-api agent layer (Python)

The part your AI agent talks to. Your own agent (for example a local Codex)
connects over **MCP** and gets four tools: list and read the APIs, propose a
change, and ask for it to be applied. Every call goes through a **role
check**, **strict argument validation** and then the Go server, which keeps
final authority. **Nothing changes until a person approves**: the agent can
only propose (the Go server stores the proposal) and ask (this layer records
an approval request). The owner looks at the change and approves it over
HTTP, and only then the Go server runs its own apply (policy check, stale
check, one transaction, snapshot first).

The default install needs **no model SDK and no model API key**. A model loop
inside this server (`POST /agent/tasks`, Anthropic Messages API or OpenAI
Responses API) is an optional extra, for when you want the server itself to
work out plain-language requests.

> Local and private like the rest of the repo: loopback only, one machine.
> Tests and the bench use a scripted model; no model API has been called with
> a real key yet (see [What is real](#what-is-real-and-what-is-mocked)).

```
your agent ──MCP (stdio)──▶ iapi-agent mcp            agent key → user + role (viewer | editor | owner)
(e.g. Codex)                  │ per-key rate limit
                              ▼
                 tool executor: role check → pydantic strict validation → Go client
                   │   list_contracts, get_contract          (viewer+)
                   │   propose_change, request_apply         (editor+)
                   ▼
                 Go server /v1 (admin token, never shown to the agent) ──▶ PostgreSQL 16

owner ──HTTP──▶ GET  /agent/approvals                  what is waiting, with the proposed change
               POST /agent/approvals/{id}/approve    ──▶ Go server apply (with the approved
               POST /agent/approvals/{id}/reconcile        content hash; the only write path;
                    (only an approval already approved)    Go applies at most once)

optional extra: POST /agent/tasks ──▶ model loop (Anthropic | OpenAI) ──▶ the same tool executor
```

## Run it (owner only)

Needs Python 3.11 or newer and the Go server running (see the top-level
README); the agent reads the same admin token (`IAPI_ADMIN_TOKEN` or
`IAPI_TOKEN_FILE`).

```sh
cd agent && python -m pip install -e .
iapi-agent add-user me owner         # prints your owner key once: save it now, `approve` asks for it
iapi-agent add-user codex editor     # a key for your agent
iapi-agent serve                     # the approval server on 127.0.0.1:8790
```

Then connect your agent (see [MCP front door](#mcp-front-door)), ask it for
an API, and approve what it proposed:

```sh
KEY='paste-the-owner-key-printed-by-add-user'
curl -s 127.0.0.1:8790/agent/approvals -H "Authorization: Bearer $KEY"     # look at the change first
```

Find the approval with `"status":"pending"` whose `change.proposed` is the
change you want, and approve that id (not simply the first one):

```sh
ID='the id you checked'
curl -s -X POST "127.0.0.1:8790/agent/approvals/$ID/approve" -H "Authorization: Bearer $KEY"
```

### Optional: a model loop on this server

Install the extra for the model API you use, set `IAPI_AGENT_PROVIDER`, and
`POST /agent/tasks` takes a plain-language request. A real model call costs
money on your own account. Without the extra, `/agent/tasks` answers 501
with what to do instead, and `serve` refuses to start if
`IAPI_AGENT_PROVIDER` names an SDK that is not installed.

```sh
python -m pip install -e '.[anthropic]'    # or '.[openai]', or '.[models]' for both
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
IAPI_AGENT_PROVIDER=anthropic iapi-agent serve   # default model claude-opus-5-6, effort medium
# or: OPENAI_API_KEY=... IAPI_AGENT_PROVIDER=openai IAPI_AGENT_MODEL=<your model> iapi-agent serve

KEY='paste-the-key-printed-by-add-user'
curl -s 127.0.0.1:8790/agent/tasks -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"message":"make a notes API with a required title and a text body"}'
# the answer lists approvals_requested; look at each one and approve its id as above
```

Notes on the Anthropic default: `claude-opus-5-6` needs 30-day data
retention on the API account. Requests use server-side refusal fallbacks
(`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`), so a
policy decline is retried on a fallback model inside the same call; turn it
off with `AnthropicProvider(..., fallbacks=False)`.

Settings (env): `IAPI_URL`, `IAPI_ADMIN_TOKEN` / `IAPI_TOKEN_FILE`,
`IAPI_AGENT_PROVIDER` (`none` by default, or `anthropic` / `openai`; before this
version an unset provider meant `anthropic`, so `serve` refuses to start when
`IAPI_AGENT_MODEL` or `IAPI_AGENT_EFFORT` is set without it, and warns when only a
model API key is set),
`IAPI_AGENT_MODEL`, `IAPI_AGENT_EFFORT`,
`IAPI_AGENT_MODEL_TIMEOUT` (60s), `IAPI_AGENT_MODEL_RETRIES` (2),
`IAPI_AGENT_GO_TIMEOUT` (10s), `IAPI_AGENT_PROPOSE_TIMEOUT` (150s),
`IAPI_AGENT_TASK_DEADLINE` (300s), `IAPI_AGENT_MAX_STEPS` (8),
`IAPI_AGENT_RATE_LIMIT` (10 tasks/min/user), `IAPI_AGENT_USERS_FILE`,
`IAPI_AGENT_AUDIT_LOG`, `IAPI_AGENT_DB`.

## Rules the code enforces

| Rule | Where |
|---|---|
| The model is offered only the tools its caller's role allows, and the executor checks the role again on every call (a hallucinated or hidden tool name is refused) | `tools.py` `allowed`, `tools_for` |
| No tool applies anything. `request_apply` records a request; only an **owner** calls the Go apply, by `POST /agent/approvals/{id}/approve` or, for an approval already approved whose outcome is unknown, `.../reconcile`. Go applies a proposal at most once | `approvals.py`, `app.py` |
| `request_apply` only accepts a proposal this user made through the agent, with status `needs_confirmation`; blocked, noop or foreign proposals are refused | `tools.py` `_request_apply` |
| Arguments are validated strictly (names `^[a-z][a-z0-9_]{0,39}$`, 5 field types, ≤40 fields, no unknown keys, defaults up to 200 characters sent as JSON and checked by Go against the field's type, no type coercion) **before** the Go server is called; the Go server validates again | `tools.py` |
| Model turns that end in refusal, truncation or a schema failure run **none** of their tool calls | `loop.py` |
| Bounds: SDK retries per model call, each HTTP attempt capped by the task's remaining time, `max_steps` per task, a task deadline, ≤8 tool calls per turn, Go call timeouts (longer for propose, which may run the Go planner) | `config.py`, `loop.py` |
| An approval is claimed once: pending → applying is a single conditional UPDATE in SQLite, a reject only works while pending, and only one open approval can exist per proposal (unique index). The apply itself may be sent again by reconcile; Go's row lock makes it happen at most once | `approvals.py` |
| Fields go to the Go server as JSON (`POST /v1/proposals`), never as text for a planner to parse, so defaults like `"tea and coffee"` arrive exactly as given | `goclient.py`, Go `ProposeFields` |
| The owner is shown the change as the Go server validated it (kind, fields, types, defaults, from-version), and at approval the layer reads the proposal back from Go and refuses if it is no longer exactly that, or no longer pending | `approvals.py` |
| An apply answer is trusted only if it confirms the apply. Every approve, re-apply and reconcile settles through one function (`_settle`), from Go's record of the proposal, and only if the approval is still undecided; a claimed approval never goes back to `pending`, so a reject cannot win after an apply may have been sent. Content that differs from what the owner saw is never applied: the apply call carries Go's own hash of the approved content (`content_sha256`), and Go compares it inside the proposal's row lock, on the content read under that lock, so nothing can change between the check and the apply. A lost or odd answer is settled by reading the proposal back from Go, but only a final Go state settles it (`applied`, or `failed`/`blocked`/`noop`); `needs_confirmation` may mean Go's apply is still running, so the approval stays `unknown`. `POST /agent/approvals/{id}/reconcile` reads again and, if Go still shows `needs_confirmation`, sends the approved apply again: Go locks the proposal row, so a second apply can never apply twice (tested against the real server) | `approvals.py` |
| A decision and its proposal's recorded status change in one transaction, and the check that a proposal may still be requested runs in the same transaction as the request | `approvals.py` |
| The record file has a format version; a file from an older version is refused with a clear message, unchanged | `approvals.py` |
| A failed task withdraws (cancels) the approvals it asked for; an applied or rejected proposal cannot be asked for again; the same failing call twice in one task stops the task; an answer that arrives after the deadline is neither accepted nor acted on | `loop.py`, `tools.py` |
| Records are scoped to the Go server URL, so a record made against another server is never looked up by id | `approvals.py` |
| After every failed task (and every failed approval) the layer re-reads each live contract's version plus its row count and md5 from the Go server and compares with the state before; the result is in the task answer and in metrics | `loop.py`, `approvals.py` |
| The Go admin token stays in the Go client. Tests check it never appears in any request body sent to a model | `goclient.py`, tests |
| Agent keys are stored as SHA-256 only (file mode 0600); the audit log (JSON lines) holds no keys, tokens or message text | `auth.py`, `audit.py` |
| Loopback only: the Go URL must be loopback, and `serve` refuses a non-loopback address | `config.py`, `cli.py` |
| Another computer gets in only through `share`, which you start: only computers that used a one-time code, only the four tools, always as an editor | `link.py` |

## What is real and what is mocked

| Part | Status |
|---|---|
| FastAPI app, roles, rate limit, approvals, metrics, audit log | **Real**, tested |
| MCP front door (`iapi-agent mcp`) | **Real**, tested in-process and as a stdio subprocess with the official MCP client |
| Default install with no model SDK | **Real**: CI installs it in a fresh environment, checks that `anthropic` and `openai` are absent, and runs MCP → approval against the real Go server |
| Tool executor and argument validation | **Real**, tested |
| Go server + PostgreSQL in integration tests and the bench | **Real** (Go side runs its `mock` planner) |
| `anthropic` / `openai` SDK clients, optional extra (request building, parsing, retries, timeouts) | **Real SDK code**, pointed at a **scripted test double** (`iapi_agent/fakemodel.py`) through an HTTP transport |
| Model answers | **Scripted**. No real model API call has been made yet: that needs the owner's own key and costs money |

## MCP front door

`iapi-agent mcp` serves the same four tools over MCP (stdio) to an MCP
client, such as a local coding agent. There the client is the model, so no
model API is called. The key in `IAPI_AGENT_KEY` decides the role, and every
call goes through the same executor (role check, strict validation, Go
server). A change requested over MCP lands in the same SQLite approval
record and waits for an owner's `POST /agent/approvals/{id}/approve` on the
HTTP server. There is **no approve tool over MCP, for any role**: approving
stays a person's step. The key is checked again on every call (a removed key
or a changed role takes effect at once), tool calls are limited per key
(`IAPI_AGENT_MCP_RATE_LIMIT`, 30 a minute, per process), and only one
`propose_change` runs at a time per process. Structured proposals (`POST /v1/proposals`) do not call
the Go planner, so no model is called over MCP.

Use the `codex` key from [Run it](#run-it-owner-only) (add a key per agent
with `iapi-agent add-user NAME editor`).

Client config (the usual `mcpServers` shape; adapt to your client):

```json
{"mcpServers": {"intelligent-api": {
  "command": "iapi-agent", "args": ["mcp"],
  "env": {"IAPI_AGENT_KEY": "<the codex key>"}}}}
```

For Codex, the same goes in `~/.codex/config.toml` as
`[mcp_servers.intelligent-api]` (see the top-level README, step 3). In
`codex exec`, which cannot ask you to allow a tool call, add
`default_tools_approval_mode = "approve"` to that table so the calls are not
cancelled. It is scoped to this server and does not approve any API change:
approving stays the owner's step over HTTP.

What a client sees, so it can decide without guessing:

- **Two steps.** `propose_change` only proposes, and its result says
  `"in_approval_list": false` with a `next_step`: for `needs_confirmation`,
  call `request_apply` with that id; for `noop` or `blocked`, do not.
  `request_apply` adds the proposal to the approval list on this computer
  (one pending row in the local record), contacts nobody and changes no
  data; its result says `"in_approval_list": true`.
- **Tool annotations.** `list_contracts` and `get_contract` are read only.
  `propose_change` and `request_apply` write only to this server's proposal
  and approval records: not read only, not destructive, and
  `request_apply` is idempotent (asking again returns the same approval). No
  tool reaches anything outside this computer (`openWorldHint` false).
- **Server instructions** repeat the two steps and say to report a change as
  waiting for approval only after `request_apply` succeeded.

If `GET /agent/approvals` is empty after an agent says a change is waiting,
it stopped after `propose_change`; ask it to call `request_apply` with the
id from that result.

## The ChatGPT and Codex plugin

`plugins/intelligent-api` bundles `iapi-agent mcp` with two skills (how to
ask for an API, and setup). Codex 0.176 and later first shows a model only a
skill's **name**, not its description, so the names say what the skills do. It follows the
[Agent Plugins](https://agent-plugins.org) format: `plugin.json`, `mcp.json`,
`skills/`. Install steps are in the
[top-level README](../README.md#use-it-in-the-chatgpt-desktop-app-in-codex-mode-plugin).

An app starts a plugin's tools from its own copy of the plugin, without your
shell's `PATH` or variables, so `iapi-agent connect-plugin` puts what it
needs at one fixed place in your home folder:

| What | Where | Why |
|---|---|---|
| The program | `~/.intelligent-api/bin/iapi-agent`, a link to the installed one | The plugin's `bin/iapi-mcp` starts this link, so nobody edits a path. Run `connect-plugin` again if you move the folder or make a new venv |
| The agent key | `~/.intelligent-api/plugin-connection.json` (0600) | Made on this computer for the user `chatgpt-plugin`, role editor. It is never printed and never in the plugin or the repo. An owner's key there is refused |
| Settings | the same file | `IAPI_URL`, `IAPI_TOKEN_FILE`, `IAPI_AGENT_USERS_FILE`, `IAPI_AGENT_DB`, `IAPI_AGENT_AUDIT_LOG` and `IAPI_AGENT_APPROVAL_URL`, if they were set when you ran it. `IAPI_ADMIN_TOKEN` is not saved: the plugin reads the token file |

Running it again keeps a working key and replaces a lost or revoked one.
`disconnect-plugin` revokes the key and removes the file and the link.

The connection is read on every call, so a fix counts from the next call. What
the tools answer, each with a `next_step` for the person:

| `error` | Meaning |
|---|---|
| `not_connected`, `key_not_valid` | run `connect-plugin` |
| `server_never_started` | there is no admin token file yet |
| `server_connection` | the Go server is not running (it also does not start without PostgreSQL) |
| `database_unavailable` | the Go server runs, PostgreSQL does not |
| `server_refused_token` | the running server uses another admin token than the token file |

`request_apply` also says whether the approval server is running and how the
person approves. Before `connect-plugin` has run once there is no program to
start, so the app shows the plugin's tools as failed and only the `setup`
skill can explain it.

`iapi-agent approve [ID]` is the person's side: it asks for the owner key (not
shown, not stored), lists what is waiting, and applies only after the word
`yes`, through the same HTTP calls as above. It refuses to run without a
terminal. Something typed there that is not an `iak_...` key, such as a password
entered by mistake, is not sent anywhere. Set `IAPI_AGENT_APPROVAL_URL` if you
`serve` on another port.

**A lost key**: `iapi-agent new-key NAME` gives the same user a new key and the
old one stops working. The approval server and the tools read the users file on
every request, so nothing needs a restart. It asks for a `yes` at a terminal. A
key cannot be shown again, because only its hash is stored.

## Two computers

The server can be on another of your computers (a VM, a Mac mini) while you work
with your agent on this one. Both need this repo's agent layer installed; the
other one also runs the Go server and PostgreSQL. No account, no port to open on
a router, no address to type.

On the computer with the server, and leave it running:

```sh
iapi-agent share          # prints a code that works once, for ten minutes
```

On the computer you work on, with the plugin installed, paste the line that
`share` prints into a chat. The agent calls `link_computer`, and a window asks
you whether to link. Or in Terminal:

```sh
iapi-agent link CODE      # the whole iapi1... code
iapi-agent link           # later: is it still working, and over which path
```

From then on the plugin's four tools run on the other computer. `iapi-agent
unlink` makes the plugin use this computer again. On the server's side,
`iapi-agent unshare` lists the linked computers and `iapi-agent unshare NAME`
removes one, which counts from its next call. `share --new-code` adds a computer.
You approve on the computer with the server, as before.

How it works: [iroh](https://iroh.computer) (`link.py`). Each computer makes its
own key pair. The code carries the server computer's public key and a one-time
secret, so the first contact already goes to the right computer; it then
remembers the other one's public key. After that, each dials or accepts by
public key alone, over QUIC with TLS 1.3, encrypted end to end.

| Question | Answer |
|---|---|
| What can a linked computer do? | Call the four tools, as an editor. Approving, reading rows and reaching any other program or port are not in the protocol, and a changed `share.json` cannot make it an owner |
| What can a computer that is not linked do? | Finish a handshake, if it knows the public key, and try a code: five wrong tries end the code, and it is disconnected after 20 seconds |
| Who sees what on the way? | When there is no direct path, a relay carries the encrypted traffic. It cannot read it. It sees both IP addresses, when they talk and how much. A code holds no IP address |
| Whose relay? | By default the public ones of the people who make iroh: free, no account, "development and hobby use only", rate limited, no promise that they are up. `IAPI_LINK_RELAY=https://...` on the server's computer uses only your own ([iroh-relay](https://crates.io/crates/iroh-relay)). iroh's public address lookup is not used, so neither computer publishes where it is |
| Could a web page or a file make the agent link to someone else's computer? | Not without you. `link_computer` contacts nobody until you say yes, outside the model: see below. An agent with full access to your computer can do what you can do, though, a click included |
| If the answer is lost? | The same call is sent once more with the same id, and the server gives the answer it already has. If that fails too, the tool says that the call may have run. Nothing is applied either way |
| Where are the keys? | `~/.intelligent-api/share.json` and `link.json` (0600). Whoever can read `link.json` can act as that computer: remove it with `unshare` |

`error` values on top of the ones above: `other_computer_unreachable`,
`not_linked`, `answer_lost`, `link_not_usable`; from `link_computer`: `bad_code`,
`code_not_accepted`, `person_said_no`, `no_answer`, `not_confirmed`, `cannot_ask`,
`already_asking`.

**Who is asked, and where** (`asking.py`). On a Mac, the tool opens a window of
the system's own. Elsewhere, or if the window cannot open, it asks through the
app (an MCP form). Checked with the real Codex 0.177.4 and a scripted model: on
macOS 15 the window came up with "ask for approval" and with full access, and
linked only after Link was pressed. On Linux, this is what Codex did with the form:

| Codex's permission | What the person sees | Without their yes |
|---|---|---|
| Ask for approval | Codex's own "allow this tool", then the form | not linked |
| Approve for me | the form; the automatic reviewer does not answer it | not linked |
| Full access | the form only if the app says that it can show one; else nothing | not linked, and the answer says why |

With full access Codex answers a form without fields by itself, with yes. So the
form has a field that must come back true.

**What the network must allow:** outgoing connections to port 443 of the relays
(`*.relay.n0.iroh.link`), as a WebSocket. UDP is not needed; with it, the two
computers can often connect directly. If no relay answers, `share` says so and
makes no code (`--same-network` makes one for a computer on the same network;
that code does hold this computer's IP addresses). A computer that reaches the
internet only through a proxy cannot `share` or `link` yet: iroh 2.0's Python
package has no proxy setting and does not use `HTTPS_PROXY` for relays.

**Not yet:** the APIs themselves. `/api/...` answers only on the computer with the
server, so an app on this one cannot read or save rows through the link.

A coding agent's sandbox may stop `share` ("Operation not permitted"): run it
yourself in Terminal. `link CODE` refuses to run without a terminal. Codex starts
a plugin's tools outside that sandbox, so `link_computer` can reach the network.

To try it with nothing to set up on the server's side, `scripts/link-trial.sh`
runs a throwaway server and `share` in one foreground command.

**This is a preview.** It has run between separate processes on one Linux
machine, directly and through a relay with all UDP blocked, and once between a
Linux server on the internet and a Mac, directly. Wheels exist for Apple silicon Macs and for
Linux on x86-64 and arm64 (glibc 2.28 or newer, or musl); elsewhere everything
but `share` and `link` works.

## Endpoints

| Method and path | Who | What |
|---|---|---|
| `POST /agent/tasks` `{"message": "..."}` | viewer+ | with a model extra only (501 without): runs one task; returns status, answer, failure reason, tool calls, approvals requested, whether data was unchanged after a failure |
| `GET /agent/approvals` | editor (own), owner (all) | pending and decided changes |
| `POST /agent/approvals/{id}/approve` | owner | the Go server applies the proposal; a stale or refused apply ends as `failed` |
| `POST /agent/approvals/{id}/reconcile` | owner | settles an `unknown` (or crashed `applying`) approval from the Go server's record |
| `POST /agent/approvals/{id}/reject` | owner, or the editor who asked | only while pending |
| `GET /agent/metrics` | owner | counters below |
| `GET /healthz` | anyone | provider (`none` without a model loop) and model name |

Metrics: tasks (succeeded, failed by reason), model calls, input and output
tokens, model errors by kind,
tool calls, tool success rate, tool errors by kind, unauthorized attempts
blocked (by kind), rate-limited requests, approvals (requested, applied,
rejected, failed), failures checked for data change and how many changed
data, task time p50/p95.

## Tests

```sh
cd agent && python -m pip install -e '.[test,models]'   # the tests drive the real SDKs against a scripted model
python -m pytest -q
```

What CI runs, the integration tests against the real Go server, the bench,
the concurrent-approval search and the model eval (a developer tool) are in
[docs/testing.md](../docs/testing.md).

## Limits (honest list)

- Keys and roles separate what the *tools* can do. They do not protect against
  a program that runs as you with full access to your files: it could read
  the admin token in `~/.intelligent-api`, or make itself an owner key. Keep your agent's own sandbox on. The plugin's
  skills tell the agent to stay out of that folder, which is an instruction,
  not a lock.
- Approvals and the agent's proposal record are in SQLite
  (`IAPI_AGENT_DB`, default `~/.intelligent-api/agent.db`, mode 0600), so a
  restart keeps them. If the process dies between "applying" and the Go
  answer, that approval stays `applying`; the Go server's own record shows
  whether the proposal was applied.
- The rate limit and metrics are per process.
- Go's admin API still accepts `POST /v1/proposals/{id}/apply` without a
  content hash, for v0.1 clients and the README's curl steps. The agent always
  sends one, and an approval record without a hash (written before hashes) is
  never applied by the agent; it fails with a note to make a new proposal. If
  Go already shows that proposal as applied (by another way), the record says
  applied, with a warning that the applied content is not the one shown.
- "Data unchanged after a failure" compares the whole server's contracts and
  row fingerprints before and after. An unrelated write at the same time
  would be counted as a change (a false alarm, never a hidden change).
- `tasks_succeeded` means the conversation ended normally, not that the
  person's goal was reached. A model eval that grades goals is in review
  (PR #5), not on main yet.
- No real model run yet; prompt quality with a real model is untested.
- No streaming; each task answers when it is done.
- The open Dec 16 question (a 503 from the Go server's Codex planner on the
  Mac mini) is not investigated here: it needs the Mac mini's planner log.
  The agent treats a 503 as a tool error, does not retry it by itself, and
  nothing is stored.
