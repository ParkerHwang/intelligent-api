package planner

import (
	"context"
	"errors"
	"testing"
)

func TestMockPlanner(t *testing.T) {
	m := MockPlanner{}
	in, err := m.Plan(context.Background(), "create notes with title!, body:text")
	if err != nil || in.Action != "define" || in.Resource != "notes" || len(in.Fields) != 2 || !in.Fields[0].Required || in.Fields[1].Type != "text" {
		t.Fatalf("define: %+v %v", in, err)
	}
	in, err = m.Plan(context.Background(), "add priority:int=0 and done:bool=false to notes")
	if err != nil || in.Action != "add_fields" || len(in.Fields) != 2 || *in.Fields[0].Default != "0" {
		t.Fatalf("add: %+v %v", in, err)
	}
	if _, err := m.Plan(context.Background(), "please do something clever"); err == nil {
		t.Fatal("expected unreadable request to fail")
	}
}

func TestCodexPlannerIsNotWired(t *testing.T) {
	if _, err := (CodexPlanner{}).Plan(context.Background(), "create x with a"); !errors.Is(err, ErrNotSignedIn) {
		t.Fatalf("got %v", err)
	}
}
