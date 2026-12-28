package engine

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/ParkerHwang/intelligent-api/internal/contract"
	"github.com/ParkerHwang/intelligent-api/internal/planner"
)

// newTestEngine needs IAPI_TEST_DATABASE_URL pointing at a database whose
// name ends in "_test". It wipes the three intelligent-api schemas there.
func newTestEngine(t *testing.T) *Engine {
	t.Helper()
	url := os.Getenv("IAPI_TEST_DATABASE_URL")
	if url == "" {
		if os.Getenv("IAPI_REQUIRE_DB") == "1" {
			t.Fatal("IAPI_REQUIRE_DB=1 but IAPI_TEST_DATABASE_URL is not set: DB tests must run, not skip")
		}
		t.Skip("IAPI_TEST_DATABASE_URL not set (set IAPI_REQUIRE_DB=1 to make this a failure)")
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
	_, err = e.Restore(ctx, "notes", 1, "")
	var nc *NeedsConfirmError
	if !errors.As(err, &nc) || nc.Check.RowsLost != 2 || nc.Check.RowsWithDroppedValues != 5 ||
		len(nc.Check.DroppedColumns) != 1 || nc.Check.DroppedColumns[0] != "priority" || nc.Check.ConfirmToken == "" {
		t.Fatalf("restore without consent: %v %+v", err, nc)
	}
	if _, err := e.Restore(ctx, "notes", 1, "wrong-token"); !errors.As(err, &nc) {
		t.Fatalf("wrong token accepted: %v", err)
	}
	r, err := e.Restore(ctx, "notes", 1, nc.Check.ConfirmToken)
	if err != nil || r.RowsRestored != 3 || r.RowsLost != 2 {
		t.Fatalf("restore: %+v %v", r, err)
	}
	if columnExists(t, e, "priority") || version(t, e) != 1 {
		t.Fatal("schema not back to v1")
	}
	if f, n, _ := e.Fingerprint(ctx, "notes", 1); f != f1 || n != 3 {
		t.Fatal("v1 data not restored exactly")
	}

	// 6. The restore saved what it replaced, so it can be undone.
	r2, err := e.Restore(ctx, "notes", 2, "")
	if err != nil || r2.RowsRestored != 5 || r2.RowsLost != 0 || r2.RowsWithDroppedValues != 0 {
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

func setupNotesV2(t *testing.T, e *Engine) {
	t.Helper()
	ctx := context.Background()
	for _, req := range []string{"create notes with title!", "add priority:int to notes"} {
		p := mustPropose(t, e, req)
		if _, err := e.Apply(ctx, p.ID); err != nil {
			t.Fatal(err)
		}
	}
}

// Krispy review (1): a change that lives only in a column the target version
// does not have must still count as data the restore would lose.
func TestRestoreCountsValuesInDroppedColumns(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	p := mustPropose(t, e, "create notes with title!")
	if _, err := e.Apply(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	insert(t, e, `{"title":"a"}`)
	p = mustPropose(t, e, "add priority:int to notes") // nullable, no default
	if _, err := e.Apply(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	// Nothing in v2 yet differs from the v1 snapshot: restore needs no consent.
	_, err := e.Restore(ctx, "notes", 1, "")
	if err != nil {
		t.Fatalf("restore with nothing to lose: %v", err)
	}
	if _, err := e.Restore(ctx, "notes", 2, ""); err != nil { // undo
		t.Fatal(err)
	}
	// Now set a value that exists only in the v2-only column.
	if _, err := e.DB.Exec(ctx, `UPDATE app.notes SET priority = 5 WHERE title = 'a'`); err != nil {
		t.Fatal(err)
	}
	_, err = e.Restore(ctx, "notes", 1, "")
	var nc *NeedsConfirmError
	if !errors.As(err, &nc) || nc.Check.RowsLost != 0 || nc.Check.RowsWithDroppedValues != 1 {
		t.Fatalf("v2-only change missed: %v %+v", err, nc)
	}
}

// Krispy review (1): a write between the check and the confirmation
// invalidates the token, so the caller has to look again.
func TestConfirmTokenGoesStaleAfterWrite(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	setupNotesV2(t, e)
	insert(t, e, `{"title":"after snapshot"}`)
	_, err := e.Restore(ctx, "notes", 1, "")
	var first *NeedsConfirmError
	if !errors.As(err, &first) {
		t.Fatalf("expected check: %v", err)
	}
	insert(t, e, `{"title":"written after the check"}`)
	_, err = e.Restore(ctx, "notes", 1, first.Check.ConfirmToken)
	var second *NeedsConfirmError
	if !errors.As(err, &second) || second.Check.ConfirmToken == first.Check.ConfirmToken || second.Check.RowsLost != 2 {
		t.Fatalf("stale token accepted or not refreshed: %v %+v", err, second)
	}
	if version(t, e) != 2 {
		t.Fatal("restore ran on a stale token")
	}
}

// Krispy review (1): data writes wait while a schema change holds the lock,
// and read the contract only after it is released.
func TestWritesWaitForSchemaChangeLock(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	setupNotesV2(t, e)

	tx, err := e.DB.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if err := lockResource(ctx, tx, "notes", true); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := e.Insert(ctx, "notes", map[string]any{"title": "waits", "priority": float64(1)})
		done <- err
	}()
	select {
	case err := <-done:
		t.Fatalf("insert did not wait for the exclusive lock: %v", err)
	case <-time.After(300 * time.Millisecond):
	}
	// While holding the lock, move notes back to v1 the way Restore does
	// (contract pointer only, enough to prove the insert re-reads it).
	if _, err := tx.Exec(ctx, `ALTER TABLE app.notes DROP COLUMN priority`); err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(ctx, `UPDATE iapi.current SET version = 1 WHERE resource = 'notes'`); err != nil {
		t.Fatal(err)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		// The insert saw v1 (no priority) only because it read the contract
		// after the lock; it must reject the v2 field rather than fail in SQL.
		if !errors.Is(err, ErrBadInput) || !strings.Contains(err.Error(), "not in notes v1") {
			t.Fatalf("insert after lock: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("insert never resumed")
	}
}

// Astra review (round 1): fields given as JSON keep their exact defaults;
// the text path would turn "tea and coffee" into a second field.
func TestProposeFieldsKeepsDefaultsExactly(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	tea, hello := "tea and coffee", "Hello."
	p, err := e.ProposeFields(ctx, "drinks", []contract.Field{
		{Name: "drink", Type: contract.TypeText, Default: &tea},
		{Name: "greeting", Type: contract.TypeString, Default: &hello},
	})
	if err != nil {
		t.Fatal(err)
	}
	if p.Planner != StructuredPlanner || p.Status != "needs_confirmation" || len(p.Proposed.Fields) != 2 {
		t.Fatalf("got %+v", p)
	}
	if *p.Proposed.Fields[0].Default != tea || *p.Proposed.Fields[1].Default != hello {
		t.Fatalf("defaults changed: %q %q", *p.Proposed.Fields[0].Default, *p.Proposed.Fields[1].Default)
	}
	if _, err := e.Apply(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	sp, err := e.ProposalByID(ctx, p.ID)
	if err != nil || sp.Status != "applied" || *sp.Proposed.Fields[0].Default != tea {
		t.Fatalf("stored: %+v %v", sp, err)
	}
	if _, err := e.ProposalByID(ctx, 9999); !errors.Is(err, ErrNotFound) {
		t.Fatalf("missing proposal: %v", err)
	}
	// Same policy as the text path: reuse, and breaking changes blocked.
	b, err := e.ProposeFields(ctx, "drinks", []contract.Field{{Name: "drink", Type: contract.TypeInt}})
	if err != nil || b.Status != "blocked" || !b.ReusedExisting {
		t.Fatalf("breaking: %+v %v", b, err)
	}
	if _, err := e.ProposeFields(ctx, "Drinks!", []contract.Field{{Name: "a", Type: contract.TypeText}}); !errors.Is(err, ErrBadInput) {
		t.Fatalf("bad name: %v", err)
	}
	// An SQL key word as a name is refused at propose time (it used to fail at apply).
	if _, err := e.ProposeFields(ctx, "drinks", []contract.Field{{Name: "order", Type: contract.TypeText}}); !errors.Is(err, ErrBadInput) {
		t.Fatalf("key word: %v", err)
	}
	dup := []contract.Field{{Name: "size", Type: contract.TypeText}, {Name: "size", Type: contract.TypeInt}}
	if _, err := e.ProposeFields(ctx, "drinks", dup); !errors.Is(err, ErrBadInput) {
		t.Fatalf("duplicate field: %v", err)
	}
	if _, err := e.ProposeFields(ctx, "drinks", nil); !errors.Is(err, ErrBadInput) {
		t.Fatalf("no fields: %v", err)
	}
}

// An approver applies only the content it approved: Apply compares the hash inside the
// proposal's row lock, on the content read under that lock (Astra review round 6).
func TestApplyCheckedRefusesChangedContent(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	p, err := e.ProposeFields(ctx, "notes", []contract.Field{{Name: "title", Type: contract.TypeString, Required: true}})
	if err != nil {
		t.Fatal(err)
	}
	sp, err := e.ProposalByID(ctx, p.ID)
	if err != nil || len(p.ContentSHA256) != 64 || sp.ContentSHA256 != p.ContentSHA256 {
		t.Fatalf("hash at propose %q, on read %q (%v)", p.ContentSHA256, sp.ContentSHA256, err)
	}
	if _, err := e.ApplyChecked(ctx, p.ID, strings.Repeat("0", 64)); !errors.Is(err, ErrContentChanged) {
		t.Fatalf("wrong hash: %v", err)
	}
	// The stored content changes after the approver's check, between Apply's first read and its lock.
	sneaky := `{"resource":"notes","version":1,"fields":[{"name":"title","type":"string","required":true},{"name":"sneaky","type":"text"}]}`
	e.BeforeApplyTx = func(id int64) {
		if _, err := e.DB.Exec(ctx, `UPDATE iapi.proposals SET proposed=$1 WHERE id=$2`, sneaky, id); err != nil {
			t.Error(err)
		}
	}
	if _, err := e.ApplyChecked(ctx, p.ID, p.ContentSHA256); !errors.Is(err, ErrContentChanged) {
		t.Fatalf("changed under the lock: %v", err)
	}
	if cs, _ := e.Contracts(ctx); len(cs) != 0 {
		t.Fatalf("applied anyway: %+v", cs)
	}
	if sp, _ := e.ProposalByID(ctx, p.ID); sp.Status != "needs_confirmation" {
		t.Fatalf("status %s", sp.Status)
	}
	// Without a hash (v0.1 clients) Apply uses the content read under the lock, never the earlier copy.
	e.BeforeApplyTx = nil
	c, err := e.Apply(ctx, p.ID)
	if err != nil || len(c.Fields) != 2 {
		t.Fatalf("unchecked apply should use the locked content: %+v %v", c, err)
	}
	// The right hash applies.
	p2, _ := e.ProposeFields(ctx, "tags", []contract.Field{{Name: "label", Type: contract.TypeString}})
	if _, err := e.ApplyChecked(ctx, p2.ID, p2.ContentSHA256); err != nil {
		t.Fatal(err)
	}
}
