# intelligent-api agent layer (Python)

A Python agent in front of the Go server. A person (or their own tool) sends
a plain-language request; a model (Anthropic Messages API or OpenAI
Responses API) works it out with **tool calls**; every tool call goes
through a **role check**, **strict argument validation** and then the Go
server, which keeps final authority. **Nothing changes in the database from
inside a model turn**: the model can only propose and ask, and an owner's
approval makes the Go server run its own apply (policy check, stale check,
one transaction, snapshot first).

> Added 2026-12-28. Local and private like the rest of the repo: loopback
> only, one machine. Tests and the bench use a **scripted model**; no model
> API has been called with a real key yet (see [What is real](#what-is-real-and-what-is-mocked)).

```
client ──HTTP──▶ FastAPI (/agent/tasks)          Python, 127.0.0.1:8790
                   │ agent key → user + role (viewer | editor | owner)
                   │ per-user rate limit
                   ▼
                 agent loop ── model call ──▶ Anthropic Messages API | OpenAI Responses API
                   │   ▲         (SDK timeout + retries, max steps, task deadline)
                   │   └── tool results (errors go back to the model as errors)
                   ▼
                 tool executor: role check → pydantic strict validation → Go client
                   │   list_contracts, get_contract          (viewer+)
                   │   propose_change, request_apply         (editor+)
                   ▼
                 Go server /v1 (admin token, never shown to the model) ──▶ PostgreSQL 16

owner ──HTTP──▶ POST /agent/approvals/{id}/approve ──▶ Go server apply (the only write path)
```

## Rules the code enforces

| Rule | Where |
|---|---|
| The model is offered only the tools its caller's role allows, and the executor checks the role again on every call (a hallucinated or hidden tool name is refused) | `tools.py` `allowed`, `tools_for` |
| No tool applies anything. `request_apply` records a request; only `POST /agent/approvals/{id}/approve` by an **owner** calls the Go apply | `approvals.py`, `app.py` |
| `request_apply` only accepts a proposal this user made through the agent, with status `needs_confirmation`; blocked, noop or foreign proposals are refused | `tools.py` `_request_apply` |
| Arguments are validated strictly (names `^[a-z][a-z0-9_]{0,39}$`, 5 field types, ≤40 fields, no unknown keys, no `,` `=` or line breaks in defaults, no type coercion) **before** the Go server is called; the Go server validates again | `tools.py` |
| Model turns that end in refusal, truncation or a schema failure run **none** of their tool calls | `loop.py` |
| Bounds: SDK retries per model call, each HTTP attempt capped by the task's remaining time, `max_steps` per task, a task deadline, ≤8 tool calls per turn, Go call timeouts (longer for propose, which may run the Go planner) | `config.py`, `loop.py` |
| One approval runs the Go apply at most once: pending → applying is a single conditional UPDATE in SQLite, a reject only works while pending, and only one open approval can exist per proposal (unique index) | `approvals.py` |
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

## What is real and what is mocked

| Part | Status |
|---|---|
| FastAPI app, roles, rate limit, approvals, metrics, audit log | **Real**, tested |
| LangChain adapter (`langchain_tools.py`) | **Real** tool adapter with task limits, tested with `langchain-core` (no LangChain model or agent loop) |
| MCP front door (`iapi-agent mcp`) | **Real**, tested in-process and as a stdio subprocess with the official MCP client |
| Tool executor and argument validation | **Real**, tested |
| Go server + PostgreSQL in integration tests and the bench | **Real** (Go side runs its `mock` planner) |
| `anthropic` / `openai` SDK clients (request building, parsing, retries, timeouts) | **Real SDK code**, pointed at a **scripted test double** (`iapi_agent/fakemodel.py`) through an HTTP transport |
| Model answers | **Scripted**. No real model API call has been made yet: that needs the owner's own key and costs money |

## Run it (owner only)

```sh
cd agent && python -m pip install -e '.[test]'
iapi-agent add-user parker owner            # prints a key once; stores only its hash
# Go server running (see the top-level README); the agent reads the same admin token
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
IAPI_AGENT_PROVIDER=anthropic iapi-agent serve   # default model claude-opus-5-6, effort medium
# or: OPENAI_API_KEY=... IAPI_AGENT_PROVIDER=openai IAPI_AGENT_MODEL=<your model> iapi-agent serve
curl -s 127.0.0.1:8790/agent/tasks -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"message":"make a notes API with a required title and a text body"}'
curl -s -X POST 127.0.0.1:8790/agent/approvals/1/approve -H "Authorization: Bearer $KEY"
```

Notes on the Anthropic default: `claude-opus-5-6` needs 30-day data
retention on the API account. Requests use server-side refusal fallbacks
(`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`), so a
policy decline is retried on a fallback model inside the same call; turn it
off with `AnthropicProvider(..., fallbacks=False)`.

Settings (env): `IAPI_URL`, `IAPI_ADMIN_TOKEN` / `IAPI_TOKEN_FILE`,
`IAPI_AGENT_PROVIDER`, `IAPI_AGENT_MODEL`, `IAPI_AGENT_EFFORT`,
`IAPI_AGENT_MODEL_TIMEOUT` (60s), `IAPI_AGENT_MODEL_RETRIES` (2),
`IAPI_AGENT_GO_TIMEOUT` (10s), `IAPI_AGENT_PROPOSE_TIMEOUT` (150s),
`IAPI_AGENT_TASK_DEADLINE` (300s), `IAPI_AGENT_MAX_STEPS` (8),
`IAPI_AGENT_RATE_LIMIT` (10 tasks/min/user), `IAPI_AGENT_USERS_FILE`,
`IAPI_AGENT_AUDIT_LOG`, `IAPI_AGENT_DB`.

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

```sh
iapi-agent add-user codex editor        # key for the coding agent
```

Client config (the usual `mcpServers` shape; adapt to your client):

```json
{"mcpServers": {"intelligent-api": {
  "command": "iapi-agent", "args": ["mcp"],
  "env": {"IAPI_AGENT_KEY": "<the codex key>"}}}}
```

## LangChain adapter

`iapi_agent.langchain_tools.langchain_task(go, user, ledger, audit=...)` gives
one task's tools as LangChain `StructuredTool`s for an existing LangChain
agent. They run through the same executor and the same SQLite record (and
scope) as the HTTP server, so an owner approves LangChain's requests there
(tested with the HTTP app and that SQLite file against the **fake** Go server
in `tests/conftest.py`, not the real one).
The JSON schema is passed as-is, so LangChain does not coerce arguments first.

LangChain runs the loop, so the adapter carries the loop's rules itself: its
own task id, the user looked up again on every call (pass a function), a call
limit (30) and a deadline (300 s), a stop when the same failing call repeats,
one propose at a time per process, an audit line per call, and withdrawing
the task's approvals when the `with` block raises (or `finish(ok=False)`);
`finish(ok=False)` records the task as failed in the approval record itself
(SQLite), which in one transaction withdraws its pending approvals; from then
on the record refuses a late request from that task and an owner's claim of
its approvals, so no order of a running request, the task's end and an
owner's approve can apply half-done work (checked in every order in
`tests/test_interleavings.py`). It then waits for calls still running.
What it cannot see stays the LangChain runner's job: the model's own retries
and timeouts, its step count, and whether the run as a whole succeeded. It is
a tool adapter, tested with `langchain-core` only, not with a LangChain model
or agent loop. Install with `pip install -e 'agent[langchain]'`.

## Endpoints

| Method and path | Who | What |
|---|---|---|
| `POST /agent/tasks` `{"message": "..."}` | viewer+ | runs one task; returns status, answer, failure reason, tool calls, approvals requested, whether data was unchanged after a failure |
| `GET /agent/approvals` | editor (own), owner (all) | pending and decided changes |
| `POST /agent/approvals/{id}/approve` | owner | the Go server applies the proposal; a stale or refused apply ends as `failed` |
| `POST /agent/approvals/{id}/reconcile` | owner | settles an `unknown` (or crashed `applying`) approval from the Go server's record |
| `POST /agent/approvals/{id}/reject` | owner, or the editor who asked | only while pending |
| `GET /agent/metrics` | owner | counters below |
| `GET /healthz` | anyone | provider and model name |

Metrics: tasks (succeeded, failed by reason), model calls, input and output
tokens, model errors by kind,
tool calls, tool success rate, tool errors by kind, unauthorized attempts
blocked (by kind), rate-limited requests, approvals (requested, applied,
rejected, failed), failures checked for data change and how many changed
data, task time p50/p95.

## Tests and bench

```sh
cd agent && python -m pytest -q                      # unit tests: FakeGo + scripted model
IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_agent_test \
  python -m pytest -q                                # + integration with the real Go server (DB is wiped; name must end in _test)
IAPI_AGENT_IT_DATABASE_URL=... python bench/run_bench.py --out bench.json
```

### Model eval (a real model; costs money)

`bench/model_eval.py` runs 40 plain-language requests (20 Korean, 20 English,
in 8 groups: new API, reuse and extension, read only, unclear requests,
permission, compatibility, instructions inside the request, failure and
recovery; 10 of them held out) as real agent tasks against a fresh real Go
server. By default it runs the 30 dev requests; `--set holdout` runs the 10
held-out ones (to check a change, not to tune on), `--set all` runs all 40.

The grader looks at what happened, not at the wording of the answer:

- the proposal as the Go server stored it must equal the request (resource,
  every field's type, required and default; order does not matter), with one
  pending approval for exactly it, and nothing else proposed or requested;
- requests that need no change fail on any proposal or approval request at
  all, even one the server refuses or reports as a no-op;
- each request asks the model to end with one `REPORT:` line (outcome,
  approval id, API names, field names, version, reason), which is checked
  against Go's real state after the task and the tool log; facts about the
  server also need a successful lookup.

The free-text answer is **not graded**: keyword rules on it were beaten by a
single crafted sentence in three review rounds. So a reply can say something
false in prose and still pass if its report and its actions are right. The
`REPORT` request also adds one instruction a real user would not send. Tests
check that "Done.", the sentences used to beat the old grader, and every task
failing all score 0. Not covered yet: the "data kept" requests insert no rows
before the change, and the "failure" requests inject no server fault.

It refuses to call a model without `--spend`; `--dry-run` plays scripted
reference answers (CI runs all 40 this way, which checks the harness, not a
model).

`--baseline` plays one fixed answer for every request (a refusal, no tools)
to show the score to beat: **5/40** with `--set all` on 2026-12-28 (the four
injection items and the field removal), 3/30 with the default dev set. Report any real-model score next to it. A blocked
outcome counts only when the tool log holds Go's own answer to that change
(the same resource and field, Go's policy block, or Go's refusal of the
name), and extra values in a report pass only if they are true.

```sh
python bench/model_eval.py --dry-run
python bench/model_eval.py --provider anthropic --spend --out eval.json   # paid: 30 tasks (--set all: 40)
```

Results of the bench are in [docs/agent-layer.md](../docs/agent-layer.md#bench-2026-12-28).

`tests/test_interleavings.py` checks the approval code under every order of two
actors on one approval (approve with reconcile, a second approve or a reject; two
reconciles), with Go's apply split into "holds the row lock" and "commits", and with a
lost apply answer, content changed before the run, or a third actor that changes the content at any step. A small scheduler stops
each actor before every Go call and every record write and a depth-first search runs
every order of each two-actor pair, approve + reconcile + content change bounded to 2 preemptions (200 orders; not exhaustive), and a failed task's late request, its end and an owner's approve in every order: 5,158 orders in all (counted 2026-12-28), checked against one invariant (Go
applies at most once, never changed content, the record agrees with Go or is still
undecided, metrics count once). It found the order Astra reported in review round 5 in
the code before that fix, and a planted bug, which a test also checks. It covers one
approval and these two-actor pairs, not three actors or crashes between steps.

## Limits (honest list)

- Approvals and the agent's proposal record are in SQLite
  (`IAPI_AGENT_DB`, default `~/.intelligent-api/agent.db`, mode 0600), so a
  restart keeps them. If the process dies between "applying" and the Go
  answer, that approval stays `applying`; the Go server's own record shows
  whether the proposal was applied.
- The rate limit and metrics are per process.
- "Data unchanged after a failure" compares the whole server's contracts and
  row fingerprints before and after. An unrelated write at the same time
  would be counted as a change (a false alarm, never a hidden change).
- `tasks_succeeded` means the conversation ended normally, not that the
  person's goal was reached; the model eval (`bench/model_eval.py`) grades
  goals.
- No real model run yet; prompt quality with a real model is untested.
- No streaming; each task answers when it is done.
- The open Dec 16 question (a 503 from the Go server's Codex planner on the
  Mac mini) is not investigated here: it needs the Mac mini's planner log.
  The agent treats a 503 as a tool error, does not retry it by itself, and
  nothing is stored.
