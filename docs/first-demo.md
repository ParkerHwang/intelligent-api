# First demo: evidence

Run on 2026-12-15 (UTC) in a Linux cloud container: Go 1.27.5, postgres (PostgreSQL) 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1)
started by `scripts/local-postgres.sh` (127.0.0.1:55432 only, scram auth,
server connects as the plain role `iapi_app`), fresh `iapi_demo` database,
synthetic data only. **Planner: MockPlanner (mocked, no model, no network).**
Not run on the Mac mini yet.

## Review checklist

| Check | Where | Result |
|---|---|---|
| First request creates `notes` v1 at `/api/notes` | demo step 1, `TestFirstDemoScenario` | pass |
| Unknown field and missing required field rejected | demo step 1 (400), test | pass |
| Second request reuses `notes` and proposes v2 (not a new endpoint) | demo step 2 (`reused_existing: true`, `kind: extend`) | pass |
| Extend leaves v1 data identical | v1 fingerprint `6fc140d9…` same in steps 1, 2 and after restore | pass |
| Breaking change blocked by Go policy | demo step 3 (`status: blocked`) | pass |
| Failure mid-change rolls back schema, contract, rows, snapshot | `TestFirstDemoScenario` (injected fault after DDL; test-only hook) | pass |
| Second proposal from the same version refused as stale | `TestStaleProposalIsRefused` | pass |
| Restore only reports loss on first call (409 + token) | demo step 4 | pass |
| Loss check counts values that live only in v2-only columns | `TestRestoreCountsValuesInDroppedColumns`, demo step 4 (`rows_with_dropped_values`) | pass |
| A write after the check makes the token stale | `TestConfirmTokenGoesStaleAfterWrite`, demo step 4b | pass |
| Data writes wait for a schema change and then use the new contract | `TestWritesWaitForSchemaChangeLock` | pass |
| Restore to v1 brings back exact v1 rows; restore is undoable | demo steps 4c and 5 (all 6 rows back, incl. the late write) | pass |
| `/v1` refuses missing or wrong admin token; token never printed | demo step 6 (401), `TestControlPlaneNeedsAdminToken`; token found 0 times in transcript | pass |
| Server listens on loopback only | `TestCheckPrivate`; manual run printed `refusing to listen on 192.168.1.10` | pass |
| Server refuses a superuser / createdb / createrole / bypassrls DB role | manual run as `iapi_admin` printed the refusal | pass |
| DB integration tests cannot skip silently | `IAPI_REQUIRE_DB=1` makes them fail; CI also fails on any `--- SKIP` | pass |

## Not verified

- Any real model in this run (the planner here is the mock). Since then, one
  real signed-in proposal succeeded on the owner's Mac mini, outside this
  server run (see [app-server-planner.md](app-server-planner.md)). The full
  server path with a real model is `scripts/smoke.sh`: 1 of 2 runs passed on
  the Mac mini (see [smoke.md](smoke.md)).
- Running the server on the Mac mini (it has Go 1.27.1 but no PostgreSQL).
- App-user auth on `/api`, large tables (snapshot copies the whole table),
  point-in-time recovery with WAL.

## `IAPI_REQUIRE_DB=1 go test -count=1 -v ./...`

```
=== RUN   TestCheckPrivate
--- PASS: TestCheckPrivate (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/cmd/intelligent-api	0.012s
=== RUN   TestControlPlaneNeedsAdminToken
--- PASS: TestControlPlaneNeedsAdminToken (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/api	0.005s
=== RUN   TestDiff
--- PASS: TestDiff (0.00s)
=== RUN   TestValidateRejectsUnsafeNames
--- PASS: TestValidateRejectsUnsafeNames (0.00s)
=== RUN   TestDefaultsAreQuoted
--- PASS: TestDefaultsAreQuoted (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/contract	0.004s
=== RUN   TestFirstDemoScenario
--- PASS: TestFirstDemoScenario (0.09s)
=== RUN   TestStaleProposalIsRefused
--- PASS: TestStaleProposalIsRefused (0.04s)
=== RUN   TestRestoreCountsValuesInDroppedColumns
--- PASS: TestRestoreCountsValuesInDroppedColumns (0.05s)
=== RUN   TestConfirmTokenGoesStaleAfterWrite
--- PASS: TestConfirmTokenGoesStaleAfterWrite (0.04s)
=== RUN   TestWritesWaitForSchemaChangeLock
--- PASS: TestWritesWaitForSchemaChangeLock (0.33s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/engine	0.562s
=== RUN   TestMockPlanner
--- PASS: TestMockPlanner (0.00s)
=== RUN   TestCodexPlannerIsNotWired
--- PASS: TestCodexPlannerIsNotWired (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/planner	0.003s
```

## `scripts/demo.sh` against a running server

Admin token is read from its 0600 file and never printed.

```

## 0. Health (which planner is active)
$ curl -X GET http://127.0.0.1:8787/healthz
{
  "ok": true,
  "planner": "mock (deterministic parser, no model)"
}

[HTTP 200]

## 1. First request from local Codex: make an API
$ curl -X POST http://127.0.0.1:8787/v1/requests -d '{"request":"create notes with title!, body:text"}'
{
  "id": 1,
  "request": "create notes with title!, body:text",
  "planner": "mock (deterministic parser, no model)",
  "resource": "notes",
  "kind": "create",
  "status": "needs_confirmation",
  "reused_existing": false,
  "added": [
    {
      "name": "title",
      "type": "string",
      "required": true
    },
    {
      "name": "body",
      "type": "text"
    }
  ],
  "proposed": {
    "resource": "notes",
    "version": 1,
    "fields": [
      {
        "name": "title",
        "type": "string",
        "required": true
      },
      {
        "name": "body",
        "type": "text"
      }
    ]
  },
  "message": "New resource \"notes\" with 2 field(s) at /api/notes. Apply to create it."
}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/v1/proposals/1/apply
{
  "applied": true,
  "contract": {
    "resource": "notes",
    "version": 1,
    "fields": [
      {
        "name": "title",
        "type": "string",
        "required": true
      },
      {
        "name": "body",
        "type": "text"
      }
    ]
  },
  "path": "/api/notes"
}

[HTTP 200]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"buy milk","body":"2L"}'
{"id":1,"created_at":"2026-12-15T17:57:35.198039+00:00","title":"buy milk","body":"2L"}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"call mom"}'
{"id":2,"created_at":"2026-12-15T17:57:35.210857+00:00","title":"call mom","body":null}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"ship demo","body":"draft PR"}'
{"id":3,"created_at":"2026-12-15T17:57:35.223299+00:00","title":"ship demo","body":"draft PR"}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"x","color":"red"}'
{
  "error": "bad input: field \"color\" is not in notes v1"
}

[HTTP 400]
$ curl -X GET http://127.0.0.1:8787/v1/resources/notes/fingerprint?version=1
{
  "columns_of_version": 1,
  "md5": "6fc140d96aa00f40e397906999adb6e8",
  "resource": "notes",
  "rows": 3
}

[HTTP 200]

## 2. Second request describes notes again: server reuses and extends the contract
$ curl -X POST http://127.0.0.1:8787/v1/requests -d '{"request":"make notes api with title, body:text, priority:int=0"}'
{
  "id": 2,
  "request": "make notes api with title, body:text, priority:int=0",
  "planner": "mock (deterministic parser, no model)",
  "resource": "notes",
  "kind": "extend",
  "status": "needs_confirmation",
  "from_version": 1,
  "reused_existing": true,
  "added": [
    {
      "name": "priority",
      "type": "int",
      "default": "0"
    }
  ],
  "proposed": {
    "resource": "notes",
    "version": 2,
    "fields": [
      {
        "name": "title",
        "type": "string",
        "required": true
      },
      {
        "name": "body",
        "type": "text"
      },
      {
        "name": "priority",
        "type": "int",
        "default": "0"
      }
    ]
  },
  "message": "\"notes\" already exists (v1) at /api/notes. Extend it to v2 by adding priority:int instead of making a new endpoint? Existing clients keep working."
}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/v1/proposals/2/apply
{
  "applied": true,
  "contract": {
    "resource": "notes",
    "version": 2,
    "fields": [
      {
        "name": "title",
        "type": "string",
        "required": true
      },
      {
        "name": "body",
        "type": "text"
      },
      {
        "name": "priority",
        "type": "int",
        "default": "0"
      }
    ]
  },
  "path": "/api/notes"
}

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/v1/resources/notes/fingerprint?version=1
{
  "columns_of_version": 1,
  "md5": "6fc140d96aa00f40e397906999adb6e8",
  "resource": "notes",
  "rows": 3
}

[HTTP 200]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"v1 client still works"}'
{"id":4,"created_at":"2026-12-15T17:57:35.293445+00:00","title":"v1 client still works","body":null,"priority":0}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"v2 client","priority":3}'
{"id":5,"created_at":"2026-12-15T17:57:35.310345+00:00","title":"v2 client","body":null,"priority":3}

[HTTP 201]
$ curl -X GET http://127.0.0.1:8787/api/notes
[
  {
    "id": 1,
    "created_at": "2026-12-15T17:57:35.198039+00:00",
    "title": "buy milk",
    "body": "2L",
    "priority": 0
  },
  {
    "id": 2,
    "created_at": "2026-12-15T17:57:35.210857+00:00",
    "title": "call mom",
    "body": null,
    "priority": 0
  },
  {
    "id": 3,
    "created_at": "2026-12-15T17:57:35.223299+00:00",
    "title": "ship demo",
    "body": "draft PR",
    "priority": 0
  },
  {
    "id": 4,
    "created_at": "2026-12-15T17:57:35.293445+00:00",
    "title": "v1 client still works",
    "body": null,
    "priority": 0
  },
  {
    "id": 5,
    "created_at": "2026-12-15T17:57:35.310345+00:00",
    "title": "v2 client",
    "body": null,
    "priority": 3
  }
]

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/v1/contracts
[
  {
    "resource": "notes",
    "version": 2,
    "fields": [
      {
        "name": "title",
        "type": "string",
        "required": true
      },
      {
        "name": "body",
        "type": "text"
      },
      {
        "name": "priority",
        "type": "int",
        "default": "0"
      }
    ]
  }
]

[HTTP 200]

## 3. A breaking change is blocked by policy
$ curl -X POST http://127.0.0.1:8787/v1/requests -d '{"request":"add title:int to notes"}'
{
  "id": 3,
  "request": "add title:int to notes",
  "planner": "mock (deterministic parser, no model)",
  "resource": "notes",
  "kind": "breaking",
  "status": "blocked",
  "from_version": 2,
  "reused_existing": true,
  "reasons": [
    "field \"title\" would change type string -> int"
  ],
  "message": "This change would break existing clients or data. v1 only applies additive changes; renames, removals and type changes need an explicit migration plan."
}

[HTTP 201]

## 4. Restore to v1: first call only reports what would be lost (409 + confirm_token)
$ curl -X POST http://127.0.0.1:8787/v1/resources/notes/restore -d '{"to_version":1}'
{
  "check": {
    "rows_lost": 2,
    "dropped_columns": [
      "priority"
    ],
    "rows_with_dropped_values": 5,
    "confirm_token": "6fedbee3dec8d6465a124c0ea9ee8b82"
  },
  "error": "restore would lose data; confirm with the returned token: 2 row(s) changed since the snapshot, 5 row(s) with values in dropped column(s) [priority]"
}

[HTTP 409]

## 4b. A write after the check makes that token stale (409 again, new token)
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"late write","priority":9}'
{"id":6,"created_at":"2026-12-15T17:57:35.370816+00:00","title":"late write","body":null,"priority":9}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/v1/resources/notes/restore -d '{"to_version":1,"confirm_token":"6fedbee3dec8d6465a124c0ea9ee8b82"}'
{
  "check": {
    "rows_lost": 3,
    "dropped_columns": [
      "priority"
    ],
    "rows_with_dropped_values": 6,
    "confirm_token": "31fddf642234af3cdbcc3387e825af02"
  },
  "error": "restore would lose data; confirm with the returned token: 3 row(s) changed since the snapshot, 6 row(s) with values in dropped column(s) [priority]"
}

[HTTP 409]

## 4c. Confirm with the fresh token
$ curl -X POST http://127.0.0.1:8787/v1/resources/notes/restore -d '{"to_version":1,"confirm_token":"31fddf642234af3cdbcc3387e825af02"}'
{
  "resource": "notes",
  "from_version": 2,
  "to_version": 1,
  "used_snapshot": "notes__v1__c2",
  "saved_snapshot": "notes__v2__c3",
  "rows_restored": 3,
  "rows_lost": 3,
  "dropped_columns": [
    "priority"
  ],
  "rows_with_dropped_values": 6
}

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/api/notes
[
  {
    "id": 1,
    "created_at": "2026-12-15T17:57:35.198039+00:00",
    "title": "buy milk",
    "body": "2L"
  },
  {
    "id": 2,
    "created_at": "2026-12-15T17:57:35.210857+00:00",
    "title": "call mom",
    "body": null
  },
  {
    "id": 3,
    "created_at": "2026-12-15T17:57:35.223299+00:00",
    "title": "ship demo",
    "body": "draft PR"
  }
]

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/v1/resources/notes/fingerprint?version=1
{
  "columns_of_version": 1,
  "md5": "6fc140d96aa00f40e397906999adb6e8",
  "resource": "notes",
  "rows": 3
}

[HTTP 200]

## 5. Undo the restore (back to v2 from the snapshot the restore saved)
$ curl -X POST http://127.0.0.1:8787/v1/resources/notes/restore -d '{"to_version":2}'
{
  "resource": "notes",
  "from_version": 1,
  "to_version": 2,
  "used_snapshot": "notes__v2__c3",
  "saved_snapshot": "notes__v1__c4",
  "rows_restored": 6,
  "rows_lost": 0,
  "dropped_columns": [],
  "rows_with_dropped_values": 0
}

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/api/notes
[
  {
    "id": 1,
    "created_at": "2026-12-15T17:57:35.198039+00:00",
    "title": "buy milk",
    "body": "2L",
    "priority": 0
  },
  {
    "id": 2,
    "created_at": "2026-12-15T17:57:35.210857+00:00",
    "title": "call mom",
    "body": null,
    "priority": 0
  },
  {
    "id": 3,
    "created_at": "2026-12-15T17:57:35.223299+00:00",
    "title": "ship demo",
    "body": "draft PR",
    "priority": 0
  },
  {
    "id": 4,
    "created_at": "2026-12-15T17:57:35.293445+00:00",
    "title": "v1 client still works",
    "body": null,
    "priority": 0
  },
  {
    "id": 5,
    "created_at": "2026-12-15T17:57:35.310345+00:00",
    "title": "v2 client",
    "body": null,
    "priority": 3
  },
  {
    "id": 6,
    "created_at": "2026-12-15T17:57:35.370816+00:00",
    "title": "late write",
    "body": null,
    "priority": 9
  }
]

[HTTP 200]

## 6. Control plane without the admin token
$ curl -X GET http://127.0.0.1:8787/v1/contracts
{
  "error": "admin token required"
}

[HTTP 401]
```
