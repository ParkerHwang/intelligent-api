# App-server planner: evidence

Run on 2026-12-15 (UTC) in a Linux cloud container: Go 1.27.5, PostgreSQL 16
(role `iapi_app`, synthetic data), official `@openai/codex` 0.177.4 from npm.
**No ChatGPT sign-in exists in this container, and it cannot reach
api.openai.com**, so no real model call was made here.

Real signed-in runs were made on the owner's Mac mini by Krispy and are
reported here, not repeated: one planner-only proposal at `e15e5f0`, and two
full smoke runs (`scripts/smoke.sh`, [docs/smoke.md](smoke.md)) at `895e40b`.
**The first smoke run failed at the second model call (HTTP 503 after about
2 minutes); the second passed end to end.** See the last rows of the table
and [Preview limits](#preview-limits).

## What was checked, and against what

| Check | Against | Result |
|---|---|---|
| Valid answer becomes `Intent` (define and add_fields) | test double | pass |
| Signed out, or API-key account: `ErrNotSignedIn`, no thread started | test double (exits if a thread starts) | pass |
| Prose, extra key (`sql`), unsupported type, duplicate key, data after the object: no proposal | test double + `parseProposal` table (19 bad, 5 good inputs) | pass |
| Missing `default` key, 0 or 41 fields, default over 200 characters, unknown nested key, truncated JSON: no proposal | `parseProposal` table | pass |
| Tool starting (`item/started`) or app-server asking for approval: turn interrupted, no proposal | test double | pass |
| Turn failed, hang (timeout), crash, missing binary: no proposal | test double | pass |
| Owner's MCP server / hook / app still on after lockdown, or a tool feature stuck on: no turn started | test double (exits if a turn starts) | pass |
| Codex build without a `hooks` switch, or an MCP name that cannot be addressed: refused before any thread | test double + lockdown table | pass |
| DB URL, admin token, `PG*`, API keys never reach the app-server (also when passed as extra env) | test double (exits if it sees one) + `childEnv` table | pass |
| Every planner failure gives the same fixed 503 body, no app-server/model text | test double, HTTP handler, 5 modes with a planted secret | pass |
| Valid proposal is stored as pending; no table or column until apply | test double + PostgreSQL | pass |
| All 19 failure modes leave proposals, contracts, data, snapshots unchanged | test double + PostgreSQL | pass |
| **Lockdown on the real app-server**: canary MCP server never starts, no hook runs, thread reports MCP `disabled` with no tools, no hooks/apps/plugins | **real** Codex 0.177.4, throwaway `CODEX_HOME` | pass |
| **Model request under lockdown** offers no `mcp__canary`, `exec_command`, `write_stdin`, `view_image`, web search | **real** Codex 0.177.4, request captured by a loopback stand-in endpoint | pass |
| Control run, same setup without lockdown: canary MCP server starts, check flags it, request offers `mcp__canary` and `exec_command` | **real** Codex 0.177.4 | pass (so the test can tell the difference) |
| `initialize`, `account/read`, `Plan` against the real app-server, signed out | **real** Codex 0.177.4, fresh `CODEX_HOME` | pass |
| Server with `-planner codex` and real app-server, signed out: fixed 503, nothing proposed | **real** Codex 0.177.4 | pass |
| `RealAppServerLockdown`, `RealAppServerSignedOut`, `RealAppServerLive` at `e15e5f0` | **real** ChatGPT-bundled Codex 0.178.0-alpha.5 on the owner's Mac mini, owner's existing ChatGPT sign-in. Run and reported by Krispy, not rerun here | pass, all three |
| One real signed-in proposal (`RealAppServerLive`) | same Mac mini run: synthetic `notes` request | pass: `action=define`, `resource=notes`, 2 fields. No auth file copied, no new login needed |
| Full path, smoke run 1 at `895e40b`: request 1 proposal, separate apply, row write | Mac mini, PostgreSQL 16.16 (throwaway SCRAM cluster, loopback, no service), real signed-in Codex. Reported by Krispy | pass |
| Full path, smoke run 1: request 2 (extend `notes`) | same run | **fail: HTTP 503 after about 2 minutes.** No proposal stored, nothing applied. The reason code was not kept (the temp directory with the server log was deleted), so the cause is **not confirmed**. The time matches the 2-minute planner limit (`timed_out`), but that is an inference |
| Full path, smoke run 2 at `895e40b`: both real model calls, in-place extend of `notes`, restore to v1, v1 row checked | same Mac mini, fresh throwaway DB, logs kept. Reported by Krispy | **pass** |
| Result so far | 2 full smoke runs with a real model | **1 of 2 passed**; the other stopped safely at request 2 |

## How the lockdown works

1. **Inspect** (no thread, so no MCP server or hook can start): start
   `codex app-server --disable hooks --disable plugins --disable apps`,
   check the ChatGPT sign-in, read `experimentalFeature/list` (feature names
   in this build) and `config/read` (configured MCP server names).
2. **Locked process**: start a new app-server with `--disable` for `hooks`,
   `plugins`, `apps` (required: if this build lacks one, stop with
   `lockdown_unavailable`) and for each of these the build has: shell,
   browser, computer-use, code-mode, image, memory, goals, multi-agent,
   permission-request, sleep, tool-suggest and similar tool features; plus
   `-c web_search="disabled"` and `-c mcp_servers.<name>.enabled=false` for
   every configured MCP server (an empty `mcp_servers={}` does **not** remove
   servers; it merges, so each one is disabled by name).
3. **Verify before any turn**: every switched-off feature reads off, every
   MCP server reads disabled in the effective config; after `thread/start`
   (read-only sandbox, approval `never`, ephemeral, empty temp dir),
   `mcpServerStatus/list` must show each server `disabled` with no tools,
   `hooks/list` empty, `app/list` empty, `plugin/list` with nothing enabled.
   Otherwise `user_tool_still_enabled`, and no turn starts.
4. **During the turn**: any acting item (`commandExecution`, `fileChange`,
   `mcpToolCall`, `dynamicToolCall`, `collabAgentToolCall`, `webSearch`,
   `imageGeneration`, `subAgentActivity`, `imageView`) on `item/started`
   interrupts the turn (`turn/interrupt`) and gives no proposal. Any
   server-to-client request is refused.

### What is still there, honestly

- Under lockdown the model request still lists Codex's built-in `exec`
  (JavaScript orchestration of the remaining nested tools), `apply_patch`,
  the MCP *resource* readers (with no MCP server running there is nothing to
  read) and the `collaboration.*` sub-agent tools. `apply_patch` cannot
  write in a read-only sandbox with approval `never`, and any of these
  starting is interrupted at `item/started`. Sub-agents would run in the same
  locked process.
- `unified_exec` cannot be switched off by `--disable` in 0.177.4 (it stays
  listed as enabled), but with `shell_tool` off its `exec_command` /
  `write_stdin` tools are gone from the request, which the real-binary test
  checks.
- The owner's skills are still listed to the model as text. They have no
  tool of their own to run.
- The Mac mini runs a ChatGPT-bundled Codex 0.178.0-alpha.5. Feature names
  may differ there; a missing required switch or anything left on makes the
  planner stop (`lockdown_unavailable` / `user_tool_still_enabled`) rather
  than run. `RealAppServerLockdown` checks it against that build with a
  throwaway `CODEX_HOME`; it never touches the owner's own Codex settings.
  Krispy reports it passes on 0.178.0-alpha.5 at `e15e5f0`.

## Server run with the real app-server, signed out

```
$ CODEX_HOME=<empty dir> IAPI_DATABASE_URL=postgres://iapi_app@127.0.0.1:55432/iapi_demo intelligent-api -planner codex -codex-bin <codex 0.177.4>
2026/12/15 18:43:12 warning: codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT (requests will fail until you sign in)
2026/12/15 18:43:12 intelligent-api listening on http://127.0.0.1:8787 (planner: codex app-server (owner's own Sign in with ChatGPT), admin token in /tmp/iapi-home/.intelligent-api/admin-token)
$ curl -X POST http://127.0.0.1:8787/v1/requests -H "Authorization: Bearer <admin token>" -d '{"request":"a todo api with a title"}'
{
  "error": "codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT; nothing was proposed or applied"
}
[HTTP 503]
```

Any other planner failure answers exactly
`{"error": "the planner gave no valid proposal; nothing was proposed or applied, so the same request can be sent again"}`
with HTTP 503. The reason code (for example `tool_used_in_turn`) goes only
to the server's own log.

## Planner call log (one line per model call)

Since the first smoke run's reason code was lost, every `-planner codex`
call now writes exactly one line to the server's log, on success and on
failure:

```
codex planner: result=timed_out phase=turn total_ms=120000 limit_ms=120000 inspect_ms=800 open_ms=1500 turn_ms=117700 parse_ms=0 turn_first_event_ms=0 turn_events=3 stream_retries=1 last_event=item/agentMessage/delta
```

| Key | Meaning |
|---|---|
| `result` | `ok`, `not_signed_in`, `request_canceled` (the HTTP client went away), or a fixed reason code (`timed_out`, `app_server_exited`, `turn_failed`, …) |
| `phase` | step the call ended in: `inspect` (1st app-server: start, sign-in, feature and MCP list), `open` (2nd app-server: locked start, lockdown checks, thread start), `turn` (the model), `parse` (schema check) |
| `*_ms`, `total_ms`, `limit_ms` | time spent in each step, in total, and the limit (`-planner-timeout`) |
| `turn_first_event_ms`, `turn_events` | how soon the app-server sent anything for the turn, and how many events came (`-1`/`0`: nothing at all) |
| `stream_retries` | stream errors the app-server said it would retry by itself |
| `last_event` | protocol method name of the last turn event (only if it looks like one; otherwise `other`) |

The line holds only fixed words, numbers and a checked method name: never
the request, the model's answer, ids, paths, account details or app-server
stderr. `TestPlanLogsOneSafeLinePerCall` checks this for 10 outcomes with a
planted secret and a marked request text; `TestTraceLineIsFixedFormat` pins
the format. `scripts/smoke.sh` prints these lines at the end of every run,
also when it fails and deletes its directory.

## Preview limits

- A real model call can be slow or fail. Each call starts two fresh
  app-server processes (inspect, then locked) and then waits for the model;
  the whole call has one limit, 2 minutes by default, set with
  `-planner-timeout` (30s to 10m). On the Mac mini, 1 of 2 full smoke runs
  stopped at the second call with HTTP 503 after about 2 minutes.
- **No automatic retry.** The server never repeats a request by itself, so
  one request never becomes two model calls or two proposals behind your
  back.
- **Safe to send again.** A 503 stores nothing: no proposal, no contract, no
  table change (`TestAppServerFailureChangesNothing`). The operator can send
  the same request again; it is planned from the current contract version.
  Check the `codex planner:` log line first: `not_signed_in` needs
  `codex login`; `user_tool_still_enabled` or `lockdown_unavailable` will
  fail the same way again; `timed_out` with a large `turn_ms` may pass on a
  second try or with a longer `-planner-timeout`.
- Nothing is applied without the separate apply call, so a slow or failed
  call never leaves a half-made change.

## `IAPI_REQUIRE_DB=1 IAPI_CODEX_BIN=<codex 0.177.4> go test -count=1 -v ./...` (at `e15e5f0`)

```
--- PASS: TestCheckPrivate (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/cmd/intelligent-api	0.015s
--- PASS: TestControlPlaneNeedsAdminToken (0.00s)
--- PASS: TestSignedOutPlannerIs503 (0.01s)
2026/12/15 18:43:32 planner: no proposal (app_server_exited)
2026/12/15 18:43:32 planner: no proposal (protocol_error)
2026/12/15 18:43:32 planner: no proposal (not_a_proposal)
2026/12/15 18:43:32 planner: no proposal (turn_failed)
2026/12/15 18:43:32 planner: no proposal (user_tool_still_enabled)
--- PASS: TestPlannerFailureIsFixed503 (0.08s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/api	0.097s
--- PASS: TestDiff (0.00s)
--- PASS: TestValidateRejectsUnsafeNames (0.00s)
--- PASS: TestDefaultsAreQuoted (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/contract	0.003s
--- PASS: TestAppServerProposalIsOnlyAProposal (0.08s)
2026/12/15 18:43:32 planner: no proposal (not_a_proposal)
2026/12/15 18:43:32 planner: no proposal (proposal_outside_schema)
2026/12/15 18:43:32 planner: no proposal (proposal_outside_schema)
2026/12/15 18:43:32 planner: no proposal (proposal_outside_schema)
2026/12/15 18:43:32 planner: no proposal (not_a_proposal)
2026/12/15 18:43:32 planner: no proposal (tool_used_in_turn)
2026/12/15 18:43:32 planner: no proposal (server_request_refused)
2026/12/15 18:43:32 planner: no proposal (turn_failed)
2026/12/15 18:43:33 planner: no proposal (timed_out)
2026/12/15 18:43:33 planner: no proposal (app_server_exited)
2026/12/15 18:43:33 planner: no proposal (protocol_error)
2026/12/15 18:43:33 planner: no proposal (user_tool_still_enabled)
2026/12/15 18:43:33 planner: no proposal (user_tool_still_enabled)
2026/12/15 18:43:33 planner: no proposal (user_tool_still_enabled)
2026/12/15 18:43:33 planner: no proposal (user_tool_still_enabled)
2026/12/15 18:43:33 planner: no proposal (lockdown_unavailable)
2026/12/15 18:43:33 planner: no proposal (lockdown_unavailable)
--- PASS: TestAppServerFailureChangesNothing (1.27s)
--- PASS: TestFirstDemoScenario (0.09s)
--- PASS: TestStaleProposalIsRefused (0.03s)
--- PASS: TestRestoreCountsValuesInDroppedColumns (0.05s)
--- PASS: TestConfirmTokenGoesStaleAfterWrite (0.05s)
--- PASS: TestWritesWaitForSchemaChangeLock (0.34s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/engine	1.913s
?   	github.com/ParkerHwang/intelligent-api/internal/fakeappserver	[no test files]
--- PASS: TestAppServerReturnsStructuredProposal (0.02s)
--- PASS: TestAppServerFailuresGiveNoProposal (1.20s)
    --- PASS: TestAppServerFailuresGiveNoProposal/signed_out (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/api_key (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/not_json (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/extra_field (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/bad_type (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/dup_key (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/trailing (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/tool_use (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/server_request (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/turn_failed (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/hang (1.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/crash (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/error_text (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/leak_mcp (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/leak_hook (0.02s)
    --- PASS: TestAppServerFailuresGiveNoProposal/leak_app (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/feature_stuck (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/no_hooks_flag (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/odd_mcp_name (0.00s)
--- PASS: TestAppServerMissingBinary (0.00s)
--- PASS: TestAppServerDoesNotInheritSecrets (0.01s)
--- PASS: TestChildEnv (0.00s)
--- PASS: TestLockdownArgs (0.00s)
--- PASS: TestParseProposalMatchesSchema (0.00s)
    appserver_test.go:380: control run: canaries [mcp-started]
--- PASS: TestRealAppServerLockdown (0.83s)
--- PASS: TestRealAppServerSignedOut (0.33s)
    appserver_test.go:418: owner-only live test: set IAPI_CODEX_BIN and IAPI_CODEX_LIVE=1
--- SKIP: TestRealAppServerLive (0.00s)
--- PASS: TestMockPlanner (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/planner	2.402s
```
