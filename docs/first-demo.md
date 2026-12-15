# First demo: evidence

Run on 2026-12-15 (UTC) in a Linux cloud container: Go 1.27.5,
PostgreSQL 16.15 started by `scripts/local-postgres.sh`-style `initdb` on
127.0.0.1:55432, fresh `iapi_demo` database. **Planner: MockPlanner (mocked,
no model, no network).** Not run on the Mac mini yet.

## Review checklist

| Check | Where | Result |
|---|---|---|
| First request creates `notes` v1 at `/api/notes` | demo step 1, `TestFirstDemoScenario` | pass |
| Unknown field and missing required field rejected | demo step 1 (400), test | pass |
| Second request reuses `notes` and proposes v2 (not a new endpoint) | demo step 2 (`reused_existing: true`, `kind: extend`) | pass |
| Extend leaves v1 data identical | v1 fingerprint `1fc52227…` before and after | pass |
| v1 client still works after extend (default applied) | demo step 2, row 4 `priority: 0` | pass |
| Breaking change blocked by Go policy | demo step 3 (`status: blocked`) | pass |
| Failure mid-change rolls back schema, contract, rows, snapshot | `TestFirstDemoScenario` step 3 (injected fault after DDL; test-only hook, not exposed over HTTP) | pass |
| Two proposals from the same version: second refused as stale | `TestStaleProposalIsRefused` | pass |
| Restore refuses silent data loss | demo step 4 (409, 2 rows) | pass |
| Restore to v1 brings back exact v1 rows | demo step 4, fingerprint matches step 1 | pass |
| Restore is itself undoable | demo step 5 (5 rows back, 0 dropped), test checks id sequence | pass |
| `/v1` refuses missing or wrong admin token; token never printed | demo step 6 (401), `TestControlPlaneNeedsAdminToken` | pass |
| Server refuses `0.0.0.0` / public listen | `TestCheckPrivate`; manual run printed `refusing to listen on 0.0.0.0` | pass |

## Not verified

- Any real model: Codex app-server, Sign in with ChatGPT, token refresh.
- Running on the Mac mini (it has Go 1.27.1 but no `psql`; PostgreSQL would need installing there).
- App-user auth on `/api`, concurrency beyond one writer lock, large tables
  (snapshot copies the whole table), point-in-time recovery with WAL.
- Restore semantics for rows *edited* (not added) after a snapshot are
  covered by the EXCEPT check in code but not by a dedicated test.

## `go test -count=1 -v ./...`

```
=== RUN   TestCheckPrivate
--- PASS: TestCheckPrivate (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/cmd/intelligent-api	0.006s
=== RUN   TestControlPlaneNeedsAdminToken
--- PASS: TestControlPlaneNeedsAdminToken (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/api	0.004s
=== RUN   TestDiff
--- PASS: TestDiff (0.00s)
=== RUN   TestValidateRejectsUnsafeNames
--- PASS: TestValidateRejectsUnsafeNames (0.00s)
=== RUN   TestDefaultsAreQuoted
--- PASS: TestDefaultsAreQuoted (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/contract	0.004s
=== RUN   TestFirstDemoScenario
--- PASS: TestFirstDemoScenario (0.06s)
=== RUN   TestStaleProposalIsRefused
--- PASS: TestStaleProposalIsRefused (0.02s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/engine	0.083s
=== RUN   TestMockPlanner
--- PASS: TestMockPlanner (0.00s)
=== RUN   TestCodexPlannerIsNotWired
--- PASS: TestCodexPlannerIsNotWired (0.00s)
PASS
ok  	github.com/ParkerHwang/intelligent-api/internal/planner	0.005s
```

## `scripts/demo.sh` against a running server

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
{"id":1,"created_at":"2026-12-15T17:27:09.924701+00:00","title":"buy milk","body":"2L"}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"call mom"}'
{"id":2,"created_at":"2026-12-15T17:27:09.935584+00:00","title":"call mom","body":null}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"ship demo","body":"draft PR"}'
{"id":3,"created_at":"2026-12-15T17:27:09.94455+00:00","title":"ship demo","body":"draft PR"}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"x","color":"red"}'
{
  "error": "bad input: field \"color\" is not in notes v1"
}

[HTTP 400]
$ curl -X GET http://127.0.0.1:8787/v1/resources/notes/fingerprint?version=1 
{
  "columns_of_version": 1,
  "md5": "11fc5d834ab92556b993edb20c78e5ba",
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
  "md5": "11fc5d834ab92556b993edb20c78e5ba",
  "resource": "notes",
  "rows": 3
}

[HTTP 200]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"v1 client still works"}'
{"id":4,"created_at":"2026-12-15T17:27:09.998579+00:00","title":"v1 client still works","body":null,"priority":0}

[HTTP 201]
$ curl -X POST http://127.0.0.1:8787/api/notes -d '{"title":"v2 client","priority":3}'
{"id":5,"created_at":"2026-12-15T17:27:10.006502+00:00","title":"v2 client","body":null,"priority":3}

[HTTP 201]
$ curl -X GET http://127.0.0.1:8787/api/notes 
[
  {
    "id": 1,
    "created_at": "2026-12-15T17:27:09.924701+00:00",
    "title": "buy milk",
    "body": "2L",
    "priority": 0
  },
  {
    "id": 2,
    "created_at": "2026-12-15T17:27:09.935584+00:00",
    "title": "call mom",
    "body": null,
    "priority": 0
  },
  {
    "id": 3,
    "created_at": "2026-12-15T17:27:09.94455+00:00",
    "title": "ship demo",
    "body": "draft PR",
    "priority": 0
  },
  {
    "id": 4,
    "created_at": "2026-12-15T17:27:09.998579+00:00",
    "title": "v1 client still works",
    "body": null,
    "priority": 0
  },
  {
    "id": 5,
    "created_at": "2026-12-15T17:27:10.006502+00:00",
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

## 4. Restore to v1: refused without consent, then done with consent
$ curl -X POST http://127.0.0.1:8787/v1/resources/notes/restore -d '{"to_version":1}'
{
  "error": "restore would drop rows written after the snapshot: 2 row(s) differ from snapshot notes__v1__c2"
}

[HTTP 409]
$ curl -X POST http://127.0.0.1:8787/v1/resources/notes/restore -d '{"to_version":1,"confirm_data_loss":true}'
{
  "resource": "notes",
  "from_version": 2,
  "to_version": 1,
  "used_snapshot": "notes__v1__c2",
  "saved_snapshot": "notes__v2__c3",
  "rows_restored": 3,
  "rows_dropped": 2
}

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/api/notes 
[
  {
    "id": 1,
    "created_at": "2026-12-15T17:27:09.924701+00:00",
    "title": "buy milk",
    "body": "2L"
  },
  {
    "id": 2,
    "created_at": "2026-12-15T17:27:09.935584+00:00",
    "title": "call mom",
    "body": null
  },
  {
    "id": 3,
    "created_at": "2026-12-15T17:27:09.94455+00:00",
    "title": "ship demo",
    "body": "draft PR"
  }
]

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/v1/resources/notes/fingerprint?version=1 
{
  "columns_of_version": 1,
  "md5": "11fc5d834ab92556b993edb20c78e5ba",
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
  "rows_restored": 5,
  "rows_dropped": 0
}

[HTTP 200]
$ curl -X GET http://127.0.0.1:8787/api/notes 
[
  {
    "id": 1,
    "created_at": "2026-12-15T17:27:09.924701+00:00",
    "title": "buy milk",
    "body": "2L",
    "priority": 0
  },
  {
    "id": 2,
    "created_at": "2026-12-15T17:27:09.935584+00:00",
    "title": "call mom",
    "body": null,
    "priority": 0
  },
  {
    "id": 3,
    "created_at": "2026-12-15T17:27:09.94455+00:00",
    "title": "ship demo",
    "body": "draft PR",
    "priority": 0
  },
  {
    "id": 4,
    "created_at": "2026-12-15T17:27:09.998579+00:00",
    "title": "v1 client still works",
    "body": null,
    "priority": 0
  },
  {
    "id": 5,
    "created_at": "2026-12-15T17:27:10.006502+00:00",
    "title": "v2 client",
    "body": null,
    "priority": 3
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
