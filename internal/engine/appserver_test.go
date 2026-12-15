package engine

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/ParkerHwang/intelligent-api/internal/fakeappserver"
	"github.com/ParkerHwang/intelligent-api/internal/planner"
)

func TestMain(m *testing.M) {
	fakeappserver.MaybeRun() // this test binary doubles as the fake app-server
	os.Exit(m.Run())
}

// fakePlanner is the real AppServerPlanner talking to the TEST DOUBLE.
func fakePlanner(mode string) *planner.AppServerPlanner {
	return &planner.AppServerPlanner{
		Command: []string{os.Args[0], "-test.run=^$"},
		Env:     []string{fakeappserver.EnvMode + "=" + mode},
		Timeout: time.Second,
	}
}

func tableExists(t *testing.T, e *Engine, name string) bool {
	t.Helper()
	var ok bool
	if err := e.DB.QueryRow(context.Background(), `SELECT to_regclass($1) IS NOT NULL`, name).Scan(&ok); err != nil {
		t.Fatal(err)
	}
	return ok
}

func count(t *testing.T, e *Engine, sql string) int {
	t.Helper()
	var n int
	if err := e.DB.QueryRow(context.Background(), sql).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

// A valid app-server answer becomes a stored proposal and nothing else; the
// schema changes only when the owner applies it.
func TestAppServerProposalIsOnlyAProposal(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	e.Planner = fakePlanner(fakeappserver.OKDefine)
	p := mustPropose(t, e, "a notes api with a title and a body")
	if p.Kind != "create" || p.Status != "needs_confirmation" || p.Planner != e.Planner.Name() {
		t.Fatalf("proposal %+v", p)
	}
	if tableExists(t, e, "app.notes") || count(t, e, `SELECT count(*) FROM iapi.contracts`) != 0 {
		t.Fatal("a proposal changed the schema before apply")
	}
	if _, err := e.Apply(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	if !tableExists(t, e, "app.notes") {
		t.Fatal("apply did not create the table")
	}

	e.Planner = fakePlanner(fakeappserver.OKAdd)
	p2 := mustPropose(t, e, "notes need a priority")
	if p2.Kind != "extend" || !p2.ReusedExisting || p2.Status != "needs_confirmation" {
		t.Fatalf("proposal %+v", p2)
	}
	if n := count(t, e, `SELECT count(*) FROM information_schema.columns WHERE table_schema='app' AND table_name='notes' AND column_name='priority'`); n != 0 {
		t.Fatal("extend proposal added a column before apply")
	}
}

// Every app-server failure leaves proposals, contracts, data and snapshots
// exactly as they were.
func TestAppServerFailureChangesNothing(t *testing.T) {
	e := newTestEngine(t)
	ctx := context.Background()
	p := mustPropose(t, e, "create notes with title!, body:text")
	if _, err := e.Apply(ctx, p.ID); err != nil {
		t.Fatal(err)
	}
	insert(t, e, `{"title":"keep me"}`)
	fp, n, err := e.Fingerprint(ctx, "notes", 1)
	if err != nil {
		t.Fatal(err)
	}
	const state = `SELECT (SELECT count(*) FROM iapi.proposals) * 1000000
	  + (SELECT count(*) FROM iapi.contracts) * 1000
	  + (SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('app','iapi_snap'))`
	before := count(t, e, state)

	for _, mode := range []string{
		fakeappserver.SignedOut, fakeappserver.APIKey, fakeappserver.NotJSON,
		fakeappserver.ExtraField, fakeappserver.BadType, fakeappserver.ToolUse,
		fakeappserver.ServerRequest, fakeappserver.TurnFailed, fakeappserver.Hang,
		fakeappserver.Crash,
	} {
		e.Planner = fakePlanner(mode)
		_, err := e.Propose(ctx, "add priority:int=0 to notes")
		if !errors.Is(err, ErrPlannerUnavailable) {
			t.Fatalf("%s: want ErrPlannerUnavailable, got %v", mode, err)
		}
		if got := count(t, e, state); got != before {
			t.Fatalf("%s: state changed %d -> %d", mode, before, got)
		}
		if f, m, _ := e.Fingerprint(ctx, "notes", 1); f != fp || m != n {
			t.Fatalf("%s: data changed", mode)
		}
	}
}
