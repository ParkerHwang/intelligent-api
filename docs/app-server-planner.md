# App-server planner: evidence

Run on 2026-12-15 (UTC) in a Linux cloud container: Go 1.27.5, PostgreSQL 16
(role `iapi_app`, synthetic data), official `@openai/codex` 0.177.4 from npm.
**No ChatGPT sign-in exists in this container, and it cannot reach
api.openai.com**, so no real model call was made here.

## What was checked, and against what

| Check | Against | Result |
|---|---|---|
| Valid answer becomes `Intent` (define and add_fields) | test double | pass |
| Signed out, or API-key account: `ErrNotSignedIn`, no turn started | test double (fails if a turn starts) | pass |
| Prose, extra key (`sql`), unsupported type: no proposal | test double | pass |
| Model ran a tool, or app-server asked for approval: no proposal, request refused | test double | pass |
| Turn failed, hang (timeout), crash, missing binary: no proposal | test double | pass |
| Valid proposal is stored as pending; no table or column until apply | test double + PostgreSQL | pass |
| All 10 failure modes leave proposals, contracts, data, snapshots unchanged | test double + PostgreSQL | pass |
| Signed-out planner gives HTTP 503 with the `codex login` hint | test double, HTTP handler | pass |
| `initialize` and `account/read` against the real app-server, signed out | **real** Codex 0.177.4, fresh `CODEX_HOME` | pass |
| Real app-server accepts our exact `thread/start` (read-only, never, ephemeral) and `turn/start` (with `outputSchema`) | **real** Codex 0.177.4, manual probe | accepted (turn then could not reach the network) |
| Server with `-planner codex` and real app-server, signed out: 503, nothing proposed | **real** Codex 0.177.4 | pass |
| A real signed-in proposal | needs the owner's sign-in on the Mac mini | **not verified** |

## Server run with the real app-server, signed out

```
$ CODEX_HOME=<empty dir> intelligent-api -planner codex -codex-bin <codex 0.177.4> -db postgres://iapi_app@127.0.0.1:55432/iapi_demo
2026/12/15 18:07:41 warning: codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT (requests will fail until you sign in)
2026/12/15 18:07:41 intelligent-api listening on http://127.0.0.1:8787 (planner: codex app-server (owner's own Sign in with ChatGPT), admin token in /tmp/iapi-home/.intelligent-api/admin-token)
$ curl -X POST http://127.0.0.1:8787/v1/requests -d '{"request":"a todo api with a title"}'
{"error": "planner unavailable; nothing was proposed or applied: codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT"}
[HTTP 503]
```

## Real app-server probe (abridged), signed out

```
<- {"id": 2, "result": {"account": null, "requiresOpenaiAuth": true, ...}}
<- {"id": 3, "result": {"thread": {"id": "...", ...}}}       # thread/start accepted
<- {"id": 4, "result": {"turn": {"status": "inProgress", ...}}}  # turn/start with outputSchema accepted
<- {"method": "error", "params": {"error": {"message": "Reconnecting... 2/5", ...}, "willRetry": true}}
```

The planner itself stops at `account/read` when signed out and never
starts a turn; the probe sent `thread/start` and `turn/start` by hand only
to check that the real server accepts their shapes.

## `IAPI_REQUIRE_DB=1 IAPI_CODEX_BIN=<codex 0.177.4> go test -count=1 -v ./...`

```
=== RUN   TestCheckPrivate
--- PASS: TestCheckPrivate (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/cmd/intelligent-api	0.008s
=== RUN   TestControlPlaneNeedsAdminToken
--- PASS: TestControlPlaneNeedsAdminToken (0.00s)
=== RUN   TestSignedOutPlannerIs503
--- PASS: TestSignedOutPlannerIs503 (0.01s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/api	0.013s
=== RUN   TestDiff
--- PASS: TestDiff (0.00s)
=== RUN   TestValidateRejectsUnsafeNames
--- PASS: TestValidateRejectsUnsafeNames (0.00s)
=== RUN   TestDefaultsAreQuoted
--- PASS: TestDefaultsAreQuoted (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/contract	0.007s
=== RUN   TestAppServerProposalIsOnlyAProposal
--- PASS: TestAppServerProposalIsOnlyAProposal (0.05s)
=== RUN   TestAppServerFailureChangesNothing
--- PASS: TestAppServerFailureChangesNothing (1.09s)
=== RUN   TestFirstDemoScenario
--- PASS: TestFirstDemoScenario (0.07s)
=== RUN   TestStaleProposalIsRefused
--- PASS: TestStaleProposalIsRefused (0.04s)
=== RUN   TestRestoreCountsValuesInDroppedColumns
--- PASS: TestRestoreCountsValuesInDroppedColumns (0.05s)
=== RUN   TestConfirmTokenGoesStaleAfterWrite
--- PASS: TestConfirmTokenGoesStaleAfterWrite (0.03s)
=== RUN   TestWritesWaitForSchemaChangeLock
--- PASS: TestWritesWaitForSchemaChangeLock (0.34s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/engine	1.675s
?   	github.com/ParkerHwang/intelligent-api/internal/fakeappserver	[no test files]
=== RUN   TestAppServerReturnsStructuredProposal
--- PASS: TestAppServerReturnsStructuredProposal (0.01s)
=== RUN   TestAppServerFailuresGiveNoProposal
=== RUN   TestAppServerFailuresGiveNoProposal/signed_out
=== RUN   TestAppServerFailuresGiveNoProposal/api_key
=== RUN   TestAppServerFailuresGiveNoProposal/not_json
=== RUN   TestAppServerFailuresGiveNoProposal/extra_field
=== RUN   TestAppServerFailuresGiveNoProposal/bad_type
=== RUN   TestAppServerFailuresGiveNoProposal/tool_use
=== RUN   TestAppServerFailuresGiveNoProposal/server_request
=== RUN   TestAppServerFailuresGiveNoProposal/turn_failed
=== RUN   TestAppServerFailuresGiveNoProposal/hang
=== RUN   TestAppServerFailuresGiveNoProposal/crash
--- PASS: TestAppServerFailuresGiveNoProposal (1.04s)
    --- PASS: TestAppServerFailuresGiveNoProposal/signed_out (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/api_key (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/not_json (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/extra_field (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/bad_type (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/tool_use (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/server_request (0.01s)
    --- PASS: TestAppServerFailuresGiveNoProposal/turn_failed (0.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/hang (1.00s)
    --- PASS: TestAppServerFailuresGiveNoProposal/crash (0.00s)
=== RUN   TestAppServerMissingBinary
--- PASS: TestAppServerMissingBinary (0.00s)
=== RUN   TestRealAppServerSignedOut
--- PASS: TestRealAppServerSignedOut (0.21s)
=== RUN   TestRealAppServerLive
    appserver_test.go:104: owner-only live test: set IAPI_CODEX_BIN and IAPI_CODEX_LIVE=1
--- SKIP: TestRealAppServerLive (0.00s)
=== RUN   TestMockPlanner
--- PASS: TestMockPlanner (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/planner	1.254s
```
