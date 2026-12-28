# intelligent-api agent layer (Python)

A Python agent in front of the Go server. A person (or their own tool) sends
a plain-language request; a model (Anthropic Messages API or OpenAI
Responses API) works it out with **tool calls**; every tool call goes
through a **role check**, **strict argument validation** and then the Go
server, which keeps final authority. **No contract or data table changes
from inside a model turn**: the model can only propose (the Go server stores
the proposal) and ask (the agent records an approval request), and an
owner's approval makes the Go server run its own apply (policy check, stale
check, one transaction, snapshot first).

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

owner ──HTTP──▶ POST /agent/approvals/{id}/approve    ──▶ Go server apply (with the approved
               POST /agent/approvals/{id}/reconcile        content hash; the agent's only
                    (only an approval already approved)    write path; Go applies at most once)
```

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

## What is real and what is mocked

| Part | Status |
|---|---|
| FastAPI app, roles, rate limit, approvals, metrics, audit log | **Real**, tested |
| Tool executor and argument validation | **Real**, tested |
| Go server + PostgreSQL in integration tests and the bench | **Real** (Go side runs its `mock` planner) |
| `anthropic` / `openai` SDK clients (request building, parsing, retries, timeouts) | **Real SDK code**, pointed at a **scripted test double** (`iapi_agent/fakemodel.py`) through an HTTP transport |
| Model answers | **Scripted**. No real model API call has been made yet: that needs the owner's own key and costs money |

## Run it (owner only)

Needs Python 3.11 or newer and the Go server running (see the top-level
README); the agent reads the same admin token (`IAPI_ADMIN_TOKEN` or
`IAPI_TOKEN_FILE`). A real model call costs money on your own account.

```sh
# terminal 1: the agent server
cd agent && python -m pip install -e '.[test]'
iapi-agent add-user parker owner            # prints a key once; stores only its hash: copy it
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
IAPI_AGENT_PROVIDER=anthropic iapi-agent serve   # default model claude-opus-5-6, effort medium
# or: OPENAI_API_KEY=... IAPI_AGENT_PROVIDER=openai IAPI_AGENT_MODEL=<your model> iapi-agent serve

# terminal 2: a task, then the owner's approval
KEY='paste-the-key-printed-by-add-user'
ID=$(curl -s 127.0.0.1:8790/agent/tasks -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"message":"make a notes API with a required title and a text body"}' |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["approvals_requested"][0])')
curl -s -X POST "127.0.0.1:8790/agent/approvals/$ID/approve" -H "Authorization: Bearer $KEY"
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
# + integration with the real Go server. The DB is wiped and its name must end in _test;
# scripts/local-postgres.sh makes iapi_test (do not run the Go tests on it at the same time)
# and prints the PGPASSFILE line to run in each new terminal:
export PGPASSFILE="$PWD/../.iapi-pg/pgpass"   # the default place; use the path local-postgres.sh printed
export IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_test
python -m pytest -q
python bench/run_bench.py --out bench.json
```

Results of the bench are in [docs/agent-layer.md](../docs/agent-layer.md#bench-2026-12-28).

`tests/test_interleavings.py` checks the approval code under every order of two
actors on one approval (approve with reconcile, a second approve or a reject; two
reconciles), with Go's apply split into "holds the row lock" and "commits", and with a
lost apply answer, content changed before the run, or a third actor that changes the content at any step. A small scheduler stops
each actor before every Go call and every record write and a depth-first search runs
every order of each two-actor pair, and approve + reconcile + content change bounded to 2 preemptions (200 orders; not exhaustive): 5,027 orders in all (counted 2026-12-28), checked against one invariant (Go
applies at most once, never changed content, the record agrees with Go or is still
undecided, metrics count once). It found the order Astra reported in review round 5 in
the code before that fix, and a planted bug, which a test also checks. It covers one
approval; the three-actor case only within its bound; and not a process crash
between steps, a timeout before commit or a failed read.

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
  person's goal was reached. A model eval that grades goals is in review
  (PR #5), not on main yet.
- No real model run yet; prompt quality with a real model is untested.
- No streaming; each task answers when it is done.
- The open Dec 16 question (a 503 from the Go server's Codex planner on the
  Mac mini) is not investigated here: it needs the Mac mini's planner log.
  The agent treats a 503 as a tool error, does not retry it by itself, and
  nothing is stored.
