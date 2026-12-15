package engine

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/ParkerHwang/intelligent-api/internal/planner"
)

// newTestEngine needs IAPI_TEST_DATABASE_URL pointing at a database whose
// name ends in "_test". It wipes the three intelligent-api schemas there.
func newTestEngine(t *testing.T) *Engine {
	t.Helper()
	url := os.Getenv("IAPI_TEST_DATABASE_URL")
	if url == "" {
		t.Skip("IAPI_TEST_DATABASE_URL not set")
	}
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	var name string
	if err := pool.QueryRow(ctx, `SELECT current_database()`).Scan(&name); err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(name, "_test") {
		t.Fatalf("refusing to wipe database %q: name must end in _test", name)
	}
	if _, err := pool.Exec(ctx, `DROP SCHEMA IF EXISTS iapi, app, iapi_snap CASCADE`); err != nil {
		t.Fatal(err)
	}
	e := New(pool, planner.MockPlanner{})
	if err := e.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	return e
}

func mustPropose(t *testing.T, e *Engine, req string) *Proposal {
	t.Helper()
	p, err := e.Propose(context.Background(), req)
	if err != nil {
		t.Fatalf("propose %q: %v", req, err)
	}
	return p
}

func insert(t *testing.T, e *Engine, body string) map[string]any {
	t.Helper()
	var m map[string]any
	_ = json.Unmarshal([]byte(body), &m)
	row, err := e.Insert(context.Background(), "notes", m)
	if err != nil {
		t.Fatalf("insert %s: %v", body, err)
	}
	var out map[string]any
	_ = json.Unmarshal(row, &out)
	return out
}

func columnExists(t *testing.T, e *Engine, col string) bool {
	var n int
	if err := e.DB.QueryRow(context.Background(), `SELECT count(*) FROM information_schema.columns
		WHERE table_schema='app' AND table_name='notes' AND column_name=$1`, col).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n == 1
}

func version(t *testing.T, e *Engine) int {
	c, err := e.Current(context.Background(), e.DB, "notes")
	if err != nil || c == nil {
		t.Fatalf("current: %v %v", c, err)
	}
	return c.Version
}

func TestFirstDemoScenario(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()

	// 1. First request creates one API.
	p1 := mustPropose(t, e, "create notes with title!, body:text")
	if p1.Kind != "create" || p1.Status != "needs_confirmation" || p1.ReusedExisting {
		t.Fatalf("p1: %+v", p1)
	}
	c1, err := e.Apply(ctx, p1.ID)
	if err != nil || c1.Version != 1 || c1.Path() != "/api/notes" {
		t.Fatalf("apply p1: %+v %v", c1, err)
	}
	for _, b := range []string{`{"title":"buy milk","body":"2L"}`, `{"title":"call mom"}`, `{"title":"ship demo","body":"draft PR"}`} {
		insert(t, e, b)
	}
	if _, err := e.Insert(ctx, "notes", map[string]any{"body": "no title"}); !errors.Is(err, ErrBadInput) {
		t.Fatalf("missing required field: %v", err)
	}
	if _, err := e.Insert(ctx, "notes", map[string]any{"title": "x", "color": "red"}); !errors.Is(err, ErrBadInput) {
		t.Fatalf("unknown field: %v", err)
	}
	f1, n1, err := e.Fingerprint(ctx, "notes", 1)
	if err != nil || n1 != 3 {
		t.Fatalf("fingerprint: %v %d", err, n1)
	}

	// 2. Second request describes notes again: the server reuses and extends.
	p2 := mustPropose(t, e, "make notes api with title, body:text, priority:int=0")
	if !p2.ReusedExisting || p2.Kind != "extend" || len(p2.Added) != 1 || p2.Added[0].Name != "priority" ||
		!strings.Contains(p2.Message, "already exists") {
		t.Fatalf("p2: %+v", p2)
	}
	c2, err := e.Apply(ctx, p2.ID)
	if err != nil || c2.Version != 2 || c2.Path() != "/api/notes" {
		t.Fatalf("apply p2: %+v %v", c2, err)
	}
	if f, _, _ := e.Fingerprint(ctx, "notes", 1); f != f1 {
		t.Fatal("extend changed existing v1 data")
	}
	rows, _ := e.List(ctx, "notes")
	if len(rows) != 3 || !strings.Contains(string(rows[0]), `"priority":0`) {
		t.Fatalf("existing rows after extend: %s", rows)
	}
	old := insert(t, e, `{"title":"v1 client still works"}`) // a v1 client sends no priority
	if old["priority"].(float64) != 0 {
		t.Fatalf("default not applied: %v", old)
	}
	insert(t, e, `{"title":"v2 client","priority":3}`)

	// 3. A change that fails mid-transaction leaves everything as it was.
	before, nBefore, _ := e.Fingerprint(ctx, "notes", 2)
	p3 := mustPropose(t, e, "add archived:bool=false to notes")
	e.FailAfterDDL = func(string) error { return errors.New("injected failure after DDL") }
	if _, err := e.Apply(ctx, p3.ID); err == nil || !strings.Contains(err.Error(), "injected") {
		t.Fatalf("expected injected failure, got %v", err)
	}
	e.FailAfterDDL = nil
	if columnExists(t, e, "archived") || version(t, e) != 2 {
		t.Fatal("failed change was not rolled back")
	}
	if after, nAfter, _ := e.Fingerprint(ctx, "notes", 2); after != before || nAfter != nBefore {
		t.Fatal("failed change altered data")
	}
	var status string
	var snaps int
	_ = e.DB.QueryRow(ctx, `SELECT status FROM iapi.proposals WHERE id=$1`, p3.ID).Scan(&status)
	_ = e.DB.QueryRow(ctx, `SELECT count(*) FROM information_schema.tables WHERE table_schema='iapi_snap'`).Scan(&snaps)
	if status != "failed" || snaps != 1 { // only the snapshot from step 2 remains
		t.Fatalf("status %s, snapshots %d", status, snaps)
	}
	if _, err := e.Apply(ctx, p3.ID); !errors.Is(err, ErrNotPending) {
		t.Fatalf("re-apply of failed proposal: %v", err)
	}

	// 4. Breaking changes are blocked by policy, not by the planner.
	p4 := mustPropose(t, e, "add title:int to notes")
	if p4.Kind != "breaking" || p4.Status != "blocked" {
		t.Fatalf("p4: %+v", p4)
	}
	if _, err := e.Apply(ctx, p4.ID); !errors.Is(err, ErrNotPending) {
		t.Fatalf("apply blocked: %v", err)
	}

	// 5. Restore to v1 refuses silent data loss, then restores with consent.
	if _, err := e.Restore(ctx, "notes", 1, false); !errors.Is(err, ErrNeedsDataLoss) {
		t.Fatalf("restore without consent: %v", err)
	}
	r, err := e.Restore(ctx, "notes", 1, true)
	if err != nil || r.RowsRestored != 3 || r.RowsDropped != 2 {
		t.Fatalf("restore: %+v %v", r, err)
	}
	if columnExists(t, e, "priority") || version(t, e) != 1 {
		t.Fatal("schema not back to v1")
	}
	if f, n, _ := e.Fingerprint(ctx, "notes", 1); f != f1 || n != 3 {
		t.Fatal("v1 data not restored exactly")
	}

	// 6. The restore saved what it replaced, so it can be undone.
	r2, err := e.Restore(ctx, "notes", 2, false)
	if err != nil || r2.RowsRestored != 5 || r2.RowsDropped != 0 {
		t.Fatalf("undo restore: %+v %v", r2, err)
	}
	if f, n, _ := e.Fingerprint(ctx, "notes", 2); f != before || n != nBefore {
		t.Fatal("undo did not bring back v2 data")
	}
	next := insert(t, e, `{"title":"after undo"}`)
	if next["id"].(float64) != 6 {
		t.Fatalf("id sequence not restored: %v", next["id"])
	}
}

func TestStaleProposalIsRefused(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	p := mustPropose(t, e, "create tasks with name")
	if _, err := e.Apply(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	a := mustPropose(t, e, "add done:bool=false to tasks")
	b := mustPropose(t, e, "add due:timestamp to tasks")
	if _, err := e.Apply(ctx, a.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Apply(ctx, b.ID); !errors.Is(err, ErrStale) {
		t.Fatalf("second proposal from same version: %v", err)
	}
}
