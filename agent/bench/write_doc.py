"""Writes docs/agent-layer.md from a bench results file (run_bench.py --out)."""

import json
import sys
from pathlib import Path

d = json.load(open(sys.argv[1]))
out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parents[2] / "docs" / "agent-layer.md"
a, o = d["runs"]
rows = []
for s1, s2 in zip(a["scenarios"], o["scenarios"]):
    assert s1["scenario"] == s2["scenario"]
    met = lambda s: "met" if s["expected_met"] else "NOT met"  # noqa: E731
    detail = ""
    if "tools" in s1:
        t = ", ".join(f"{n}{'' if e is None else ' → ' + e}" for n, e in s1["tools"]) or "(no tool run)"
        detail = f"{s1['status']}{' (' + s1['failure'] + ')' if s1['failure'] else ''}; tools: {t}"
        if s1["data_unchanged_after_failure"] is not None:
            detail += f"; data unchanged: {str(s1['data_unchanged_after_failure']).lower()}"
    rows.append(f"| {s1['scenario']} | {met(s1)} | {met(s2)} | {detail} |")
m, mo = a["metrics"], o["metrics"]
keys = ["tasks", "tasks_succeeded", "tasks_failed", "model_calls", "model_input_tokens", "model_output_tokens",
        "tool_calls", "tool_calls_ok", "tool_success_rate", "blocked_unauthorized", "rate_limited_requests",
        "approvals_requested", "approvals_applied", "approvals_apply_failed", "failures_checked_for_data_change",
        "failures_that_changed_data", "task_ms_p50", "task_ms_p95"]
table = "\n".join(f"| `{k}` | {m[k]} | {mo[k]} |" for k in keys)
join = lambda dct: ", ".join(f"{k} {v}" for k, v in dct.items())  # noqa: E731
when = d["run_at_utc"].replace("T", " ").replace("+00:00", "")
extra = ""
if d.get("mcp"):
    x = d["mcp"]
    extra = (f"\n### MCP front door\n\n`iapi-agent mcp` as a real stdio subprocess, driven by the official MCP "
             f"client, against a fresh Go server: **{x['met']}/{x['count']} checks met**, {x['tool_calls']} tool calls, "
             f"p50 {x['call_ms_p50']} ms, max {x['call_ms_max']} ms per call (no model involved: the MCP client is the agent; "
             f"{x['tool_calls']} samples including denied calls, so not a performance figure).\n\n"
             + "\n".join(f"- {k}: {'met' if v else 'NOT met'}" for k, v in x["checks"].items()) + "\n")
doc = f"""# Agent layer: design and measured results

The Python agent layer lives in [`agent/`](../agent/README.md). This page
records why it is built this way and what was measured, with dates. It is
written by `agent/bench/write_doc.py` from the bench's results file.

## Design in one paragraph

The Go server already split every change into **propose** (planner output,
checked by Go policy, stored as a pending proposal) and **apply** (one
transaction, snapshot first, stale check). The agent layer keeps that split
and adds a person-facing approval step on top: the model can call
`propose_change` and `request_apply`, but `request_apply` only records a
request. An owner's `POST /agent/approvals/{{id}}/approve` is the only path
that calls the Go apply, and a conditional update in SQLite makes sure one
approval runs it at most once. Roles decide which tools a model is offered
and are checked again when a tool runs. Arguments are validated before the
Go server sees them; the Go server validates again.

## Bench {when[:10]}

Run at {when} UTC on code commit `{d['git']}`, in a Linux container: real
Go server (`-planner mock`) and PostgreSQL 16, real `anthropic` and `openai`
SDK clients, **scripted model answers** (no model API called; the token
counts below are the fake's placeholder usage, 1 in and 1 out per call). The
same {a['scenario_count']} checks ran once per provider (Anthropic Messages
API wire format, OpenAI Responses API wire format); {d['seconds']} s in total.

```sh
IAPI_AGENT_IT_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_agent_test \\
  python agent/bench/run_bench.py --out bench.json
python agent/bench/write_doc.py bench.json
```

**Result: {a['expected_met']}/{a['scenario_count']} expected outcomes met with
each provider. The Go admin token appeared in 0 model requests.**

The scenario mix is deliberately adversarial (bad arguments, a viewer trying
to write, model timeouts, refusals). So the tool success rate below
measures the mix, not model quality: every failed tool call in it was meant
to fail.

| Metric | Anthropic | OpenAI |
|---|---|---|
{table}

- `tasks_failed` by reason (each provider): {join(m['task_failures_by_reason'])}.
- Tool errors by kind: {join(m['tool_errors_by_kind'])}.
- Unauthorized attempts blocked: {join(m['blocked_unauthorized_by_kind'])}.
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
{chr(10).join(rows)}
{extra}
## Not measured yet

- **A real model.** Real Anthropic or OpenAI calls need the owner's own key
  and are paid. Planned check: the same scenarios with free-form requests,
  measuring whether the model picks the right tool and arguments.
- The Dec 16 Mac mini 503 from the Go server's Codex planner (cause not
  confirmed). The agent layer reports it as a tool error and never retries
  it on its own.
"""
out.write_text(doc)
print(f"wrote {out}")
