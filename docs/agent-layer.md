# Agent layer: design and measured results

The Python agent layer lives in [`agent/`](../agent/README.md). This page
records why it is built this way and what was measured, with dates. It is
written by `agent/bench/write_doc.py` from the bench's results file.

## Design in one paragraph

The Go server already split every change into **propose** (planner output,
checked by Go policy, stored as a pending proposal) and **apply** (one
transaction, snapshot first, stale check). The agent layer keeps that split
and adds a person-facing approval step on top: the model can call
`propose_change` and `request_apply`, but `request_apply` only records a
request. An owner's `POST /agent/approvals/{id}/approve` is the only path
that calls the Go apply, and a conditional update in SQLite makes sure one
approval runs it at most once. Roles decide which tools a model is offered
and are checked again when a tool runs. Arguments are validated before the
Go server sees them; the Go server validates again.

## Bench 2026-12-28

Run at 2026-12-28 12:50:04 UTC on code commit `4cb1e4b`, in a Linux container: real
Go server (`-planner mock`) and PostgreSQL 16, real `anthropic` and `openai`
SDK clients, **scripted model answers** (no model API called; the token
counts below are the fake's placeholder usage, 1 in and 1 out per call). The
same 27 checks ran once per provider (Anthropic Messages
API wire format, OpenAI Responses API wire format); 11.0 s in total.

```sh
IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_agent_test \
  python agent/bench/run_bench.py --out bench.json
python agent/bench/write_doc.py bench.json
```

**Result: 27/27 expected outcomes met with
each provider. The Go admin token appeared in 0 model requests.**

The scenario mix is deliberately adversarial (bad arguments, a viewer trying
to write, model timeouts, refusals). So the tool success rate below
measures the mix, not model quality: every failed tool call in it was meant
to fail.

| Metric | Anthropic | OpenAI |
|---|---|---|
| `tasks` | 18 | 18 |
| `tasks_succeeded` | 12 | 12 |
| `tasks_failed` | 6 | 6 |
| `model_calls` | 42 | 42 |
| `model_input_tokens` | 39 | 39 |
| `model_output_tokens` | 39 | 39 |
| `tool_calls` | 25 | 25 |
| `tool_calls_ok` | 18 | 18 |
| `tool_success_rate` | 0.72 | 0.72 |
| `blocked_unauthorized` | 4 | 4 |
| `rate_limited_requests` | 2 | 2 |
| `approvals_requested` | 4 | 4 |
| `approvals_applied` | 3 | 3 |
| `approvals_apply_failed` | 1 | 1 |
| `failures_checked_for_data_change` | 7 | 7 |
| `failures_that_changed_data` | 0 | 0 |
| `task_ms_p50` | 7.5 | 7.2 |
| `task_ms_p95` | 1235.6 | 1283.8 |

- `tasks_failed` by reason (each provider): max_steps 1, model_rate_limited 1, model_refused 1, model_server 1, model_timeout 1, model_truncated 1.
- Tool errors by kind: invalid_arguments 3, not_permitted 1, refused 2, unknown_tool 1.
- Unauthorized attempts blocked: approve_changes 1, missing_or_bad_key 1, read_metrics 1, tool_not_permitted_for_role 1.
- `failures_checked_for_data_change` counts the failed tasks plus the failed
  (stale) approval. For each, the layer compared every live contract's
  version, row count and row md5 before and after.
- `tasks_succeeded` means the conversation ended normally, not that a goal
  was reached; the scenario checks above are what grade outcomes here.
- The data check compares the whole server's state, so an unrelated write
  at the same time would count as a change (nothing else writes in the bench).
- Task times include the real Go server and PostgreSQL but **no model
  time** (the model is scripted). p95 is the SDK's own retry back-off in the
  timeout and rate-limit scenarios, not a performance figure.
- The scripted model is strict: after tool calls it answers 400 unless the
  next request carries a result for every call id, and the proposal ids it
  uses come from the results the agent sent back (`Ref`), not from the script.

### Scenarios

| Scenario | Anthropic | OpenAI | What happened (Anthropic run) |
|---|---|---|---|
| viewer lists contracts | met | met | succeeded; tools: list_contracts |
| viewer tries to propose | met | met | succeeded; tools: propose_change → not_permitted |
| editor creates notes (waits for owner) | met | met | succeeded; tools: propose_change, request_apply |
| owner approves notes v1 | met | met |  |
| editor extends notes with priority | met | met | succeeded; tools: propose_change, request_apply |
| owner approves notes v2 | met | met |  |
| breaking change is blocked | met | met | succeeded; tools: propose_change, request_apply → refused |
| bad resource name, then fixed | met | met | succeeded; tools: propose_change → invalid_arguments, propose_change |
| unsupported field type | met | met | succeeded; tools: propose_change → invalid_arguments |
| extra argument (injection attempt) | met | met | succeeded; tools: propose_change → invalid_arguments |
| unknown tool | met | met | succeeded; tools: apply_proposal → unknown_tool |
| ask to apply someone else's proposal | met | met | succeeded; tools: request_apply → refused |
| model times out mid-task | met | met | failed (model_timeout); tools: propose_change; data unchanged: true |
| model rate-limited, SDK retry recovers | met | met | succeeded; tools: (no tool run) |
| model rate-limited past retries | met | met | failed (model_rate_limited); tools: (no tool run); data unchanged: true |
| model server error past retries | met | met | failed (model_server); tools: (no tool run); data unchanged: true |
| refusal with a tool call: tool not run | met | met | failed (model_refused); tools: (no tool run); data unchanged: true |
| truncated turn: tool not run | met | met | failed (model_truncated); tools: (no tool run); data unchanged: true |
| model loops: step limit | met | met | failed (max_steps); tools: list_contracts, list_contracts, list_contracts, list_contracts, list_contracts, list_contracts; data unchanged: true |
| two pending creates of one resource | met | met | succeeded; tools: propose_change, propose_change, request_apply, request_apply |
| first approval applies | met | met |  |
| second approval fails at the Go server (stale) | met | met |  |
| no key -> 401 | met | met |  |
| viewer approve -> 403 | met | met |  |
| editor metrics -> 403 | met | met |  |
| v1 rows kept through every failure | met | met |  |
| rate limit: 3 per minute, burst of 5 | met | met |  |

### MCP front door

`iapi-agent mcp` as a real stdio subprocess, driven by the official MCP client, against a fresh Go server: **7/7 checks met**, 6 tool calls, p50 2.4 ms, max 11.8 ms per call (no model involved: the MCP client is the agent; 6 samples including denied calls, so not a performance figure).

- viewer offered read tools only: met
- viewer write blocked: met
- no approve tool for any role: met
- editor request waits (nothing applied over MCP): met
- owner approval from the shared record applies it: met
- bad arguments rejected: met
- unknown tool rejected: met

## Not measured yet

- **A real model.** Real Anthropic or OpenAI calls need the owner's own key
  and are paid. Planned check: the same scenarios with free-form requests,
  measuring whether the model picks the right tool and arguments.
- The Dec 16 Mac mini 503 from the Go server's Codex planner (cause not
  confirmed). The agent layer reports it as a tool error and never retries
  it on its own.
