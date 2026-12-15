package planner

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/ParkerHwang/intelligent-api/internal/fakeappserver"
)

func TestMain(m *testing.M) {
	fakeappserver.MaybeRun() // this binary doubles as the fake app-server
	os.Exit(m.Run())
}

// fake returns a planner wired to the TEST DOUBLE (not a model).
func fake(mode string) *AppServerPlanner {
	return &AppServerPlanner{
		Command: []string{os.Args[0], "-test.run=^$"},
		Env:     []string{fakeappserver.EnvMode + "=" + mode},
		Timeout: 3 * time.Second,
	}
}

func TestAppServerReturnsStructuredProposal(t *testing.T) {
	in, err := fake(fakeappserver.OKDefine).Plan(context.Background(), "a notes api with a title and a body")
	if err != nil {
		t.Fatal(err)
	}
	if in.Action != "define" || in.Resource != "notes" || len(in.Fields) != 2 || !in.Fields[0].Required || in.Fields[1].Type != "text" || !strings.HasPrefix(in.Planner, "codex app-server") {
		t.Fatalf("got %+v", in)
	}
	in, err = fake(fakeappserver.OKAdd).Plan(context.Background(), "notes need a priority")
	if err != nil || in.Action != "add_fields" || in.Fields[0].Default == nil || *in.Fields[0].Default != "0" {
		t.Fatalf("got %+v %v", in, err)
	}
}

func TestAppServerFailuresGiveNoProposal(t *testing.T) {
	cases := []struct {
		mode string
		want error
		text string
	}{
		{fakeappserver.SignedOut, ErrNotSignedIn, "codex login"},
		{fakeappserver.APIKey, ErrNotSignedIn, "Sign in with ChatGPT"},
		{fakeappserver.NotJSON, ErrPlanner, "not a proposal"},
		{fakeappserver.ExtraField, ErrPlanner, "unknown field"},
		{fakeappserver.BadType, ErrPlanner, "type"},
		{fakeappserver.ToolUse, ErrPlanner, "used a tool"},
		{fakeappserver.ServerRequest, ErrPlanner, "refused"},
		{fakeappserver.TurnFailed, ErrPlanner, "turn failed"},
		{fakeappserver.Hang, ErrPlanner, "deadline"},
		{fakeappserver.Crash, ErrPlanner, "exited"},
	}
	for _, c := range cases {
		t.Run(c.mode, func(t *testing.T) {
			p := fake(c.mode)
			p.Timeout = time.Second
			in, err := p.Plan(context.Background(), "a notes api with a title")
			if !errors.Is(err, c.want) || !strings.Contains(err.Error(), c.text) {
				t.Fatalf("want %v containing %q, got %v", c.want, c.text, err)
			}
			if in.Resource != "" || len(in.Fields) != 0 {
				t.Fatalf("failure still returned a proposal: %+v", in)
			}
		})
	}
}

func TestAppServerMissingBinary(t *testing.T) {
	p := &AppServerPlanner{Command: []string{"/nonexistent/codex", "app-server"}}
	if _, err := p.Plan(context.Background(), "x"); !errors.Is(err, ErrPlanner) {
		t.Fatalf("got %v", err)
	}
}

// Opt-in: the REAL Codex app-server with a fresh, empty CODEX_HOME, so it is
// certainly signed out. Checks the handshake against the real protocol and
// that a signed-out server gives ErrNotSignedIn. Never signs in.
//
//	IAPI_CODEX_BIN=/path/to/codex go test ./internal/planner -run Real -v
func TestRealAppServerSignedOut(t *testing.T) {
	bin := os.Getenv("IAPI_CODEX_BIN")
	if bin == "" {
		t.Skip("set IAPI_CODEX_BIN to run against the real app-server")
	}
	p := &AppServerPlanner{Command: []string{bin, "app-server"}, Env: []string{"CODEX_HOME=" + t.TempDir()}, Timeout: 30 * time.Second}
	if err := p.CheckSignIn(context.Background()); !errors.Is(err, ErrNotSignedIn) {
		t.Fatalf("want ErrNotSignedIn from a fresh CODEX_HOME, got %v", err)
	}
}

// Opt-in, owner only: the REAL app-server using the owner's own existing
// `codex login` (default CODEX_HOME). Makes one model call on their plan.
//
//	IAPI_CODEX_BIN=/path/to/codex IAPI_CODEX_LIVE=1 go test ./internal/planner -run RealAppServerLive -v
func TestRealAppServerLive(t *testing.T) {
	bin := os.Getenv("IAPI_CODEX_BIN")
	if bin == "" || os.Getenv("IAPI_CODEX_LIVE") != "1" {
		t.Skip("owner-only live test: set IAPI_CODEX_BIN and IAPI_CODEX_LIVE=1")
	}
	p := &AppServerPlanner{Command: []string{bin, "app-server"}}
	in, err := p.Plan(context.Background(), "Make a notes API: title is required text, body is optional long text.")
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("proposal: %+v", in)
	if in.Action != "define" || in.Resource == "" || len(in.Fields) == 0 {
		t.Fatalf("unexpected proposal %+v", in)
	}
}
