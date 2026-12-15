package planner

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/ParkerHwang/intelligent-api/internal/fakeappserver"
)

func TestMain(m *testing.M) {
	fakeappserver.MaybeRun()    // this binary doubles as the fake app-server
	fakeappserver.MaybeRunMCP() // ... and as a canary MCP server for real-binary tests
	os.Exit(m.Run())
}

// fake returns a planner wired to the TEST DOUBLE (not a model). The planner
// appends its app-server flags after "--", where the fake reads them.
func fake(mode string) *AppServerPlanner {
	return &AppServerPlanner{
		Command: []string{os.Args[0], "-test.run=^$", "--"},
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
	want := map[string]string{
		fakeappserver.NotJSON:       ReasonNotProposal,
		fakeappserver.ExtraField:    ReasonOutsideShape,
		fakeappserver.BadType:       ReasonOutsideShape,
		fakeappserver.DupKey:        ReasonOutsideShape,
		fakeappserver.Trailing:      ReasonNotProposal,
		fakeappserver.ToolUse:       ReasonToolUsed,
		fakeappserver.ServerRequest: ReasonServerAsked,
		fakeappserver.TurnFailed:    ReasonTurnFailed,
		fakeappserver.Hang:          ReasonTimeout,
		fakeappserver.Crash:         ReasonExited,
		fakeappserver.ErrorText:     ReasonProtocol,
		fakeappserver.LeakMCP:       ReasonToolExposed,
		fakeappserver.LeakHook:      ReasonToolExposed,
		fakeappserver.LeakApp:       ReasonToolExposed,
		fakeappserver.FeatureStuck:  ReasonToolExposed,
		fakeappserver.NoHooksFlag:   ReasonLockdown,
		fakeappserver.OddMCPName:    ReasonLockdown,
	}
	for _, mode := range fakeappserver.FailureModes {
		t.Run(mode, func(t *testing.T) {
			p := fake(mode)
			p.Timeout = time.Second
			in, err := p.Plan(context.Background(), "a notes api with a title")
			if in.Resource != "" || len(in.Fields) != 0 {
				t.Fatalf("failure still returned a proposal: %+v", in)
			}
			if err == nil {
				t.Fatal("no error")
			}
			if strings.Contains(err.Error(), fakeappserver.SecretText) || strings.Contains(err.Error(), "fake:") {
				t.Fatalf("error carries app-server text: %v", err)
			}
			switch mode {
			case fakeappserver.SignedOut, fakeappserver.APIKey:
				if !errors.Is(err, ErrNotSignedIn) || !strings.Contains(err.Error(), "codex login") {
					t.Fatalf("want ErrNotSignedIn, got %v", err)
				}
			default:
				if !errors.Is(err, ErrPlanner) || ReasonOf(err) != want[mode] {
					t.Fatalf("want reason %q, got %v", want[mode], err)
				}
			}
		})
	}
}

func TestAppServerMissingBinary(t *testing.T) {
	p := &AppServerPlanner{Command: []string{"/nonexistent/codex", "app-server"}}
	if _, err := p.Plan(context.Background(), "x"); ReasonOf(err) != ReasonStart {
		t.Fatalf("got %v", err)
	}
}

// The fake exits with an error if any of these reach it, so a passing OK run
// proves the app-server never inherited them.
func TestAppServerDoesNotInheritSecrets(t *testing.T) {
	for _, k := range []string{"IAPI_DATABASE_URL", "IAPI_ADMIN_TOKEN", "DATABASE_URL", "PGPASSWORD", "PGHOST", "OPENAI_API_KEY", "GITHUB_TOKEN", "MY_SECRET"} {
		t.Setenv(k, "leak-"+k)
	}
	p := fake(fakeappserver.OKDefine)
	p.Env = append(p.Env, "IAPI_ADMIN_TOKEN=also-from-extra", "SOME_PASSWORD=x")
	if _, err := p.Plan(context.Background(), "a notes api with a title"); err != nil {
		t.Fatalf("app-server saw a secret or failed: %v", err)
	}
}

func TestChildEnv(t *testing.T) {
	base := []string{
		"PATH=/bin", "HOME=/h", "LC_ALL=C", "CODEX_HOME=/c", "HTTPS_PROXY=http://p",
		"IAPI_DATABASE_URL=postgres://x", "IAPI_ADMIN_TOKEN=t", "PGPASSWORD=p", "DATABASE_URL=d",
		"OPENAI_API_KEY=k", "AWS_SECRET_ACCESS_KEY=s", "GH_TOKEN=g", "EDITOR=vim", "SSH_AUTH_SOCK=/s",
	}
	got := childEnv(base, []string{"CODEX_HOME=/other", "IAPI_X=1", "FAKE_APPSERVER_MODE=ok"})
	want := []string{"PATH=/bin", "HOME=/h", "LC_ALL=C", "CODEX_HOME=/other", "HTTPS_PROXY=http://p", "FAKE_APPSERVER_MODE=ok"}
	if !slices.Equal(got, want) {
		t.Fatalf("childEnv:\n got %q\nwant %q", got, want)
	}
}

func TestLockdownArgs(t *testing.T) {
	inv := inventory{
		features: map[string]bool{"hooks": true, "plugins": true, "apps": true, "shell_tool": true, "unified_exec": true, "brand_new": true},
		mcp:      []string{"github", "personal_notes"},
	}
	args, off, err := inv.lockdown()
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(off, []string{"hooks", "plugins", "apps", "shell_tool"}) {
		t.Fatalf("off = %q", off)
	}
	joined := strings.Join(args, " ")
	for _, s := range []string{"--disable hooks", "--disable shell_tool", `-c web_search="disabled"`, "-c mcp_servers.github.enabled=false", "-c mcp_servers.personal_notes.enabled=false"} {
		if !strings.Contains(joined, s) {
			t.Fatalf("missing %q in %q", s, joined)
		}
	}
	// A build without one of the required switches, or an MCP name we cannot
	// address, is refused before any thread starts.
	delete(inv.features, "plugins")
	if _, _, err := inv.lockdown(); ReasonOf(err) != ReasonLockdown {
		t.Fatalf("missing plugins switch: %v", err)
	}
	inv.features["plugins"] = true
	inv.mcp = []string{"my.server"}
	if _, _, err := inv.lockdown(); ReasonOf(err) != ReasonLockdown {
		t.Fatalf("odd MCP name: %v", err)
	}
}

func TestParseProposalMatchesSchema(t *testing.T) {
	field := func(extra string) string {
		return `{"name":"title","type":"string","required":true` + extra + `}`
	}
	doc := func(fields ...string) string {
		return `{"action":"define","resource":"notes","fields":[` + strings.Join(fields, ",") + `]}`
	}
	many := func(n int) string {
		var fs []string
		for i := 0; i < n; i++ {
			fs = append(fs, fmt.Sprintf(`{"name":"f%d","type":"int","required":false,"default":null}`, i))
		}
		return doc(fs...)
	}
	ok := []struct{ name, text string }{
		{"null default", doc(field(`,"default":null`))},
		{"string default", doc(field(`,"default":"untitled"`))},
		{"40 fields", many(40)},
		{"trailing whitespace", doc(field(`,"default":null`)) + "\n  "},
		{"200-char default", doc(field(`,"default":"` + strings.Repeat("가", 200) + `"`))},
	}
	for _, c := range ok {
		if _, err := parseProposal(c.text); err != nil {
			t.Errorf("%s: %v", c.name, err)
		}
	}
	bad := []struct{ name, text, reason string }{
		{"missing default key", doc(field(``)), ReasonOutsideShape},
		{"0 fields", doc(), ReasonOutsideShape},
		{"41 fields", many(41), ReasonOutsideShape},
		{"201-char default", doc(field(`,"default":"` + strings.Repeat("a", 201) + `"`)), ReasonOutsideShape},
		{"number default", doc(field(`,"default":5`)), ReasonOutsideShape},
		{"duplicate top key", `{"action":"define","action":"add_fields","resource":"notes","fields":[` + field(`,"default":null`) + `]}`, ReasonOutsideShape},
		{"duplicate nested key", doc(`{"name":"title","name":"body","type":"string","required":true,"default":null}`), ReasonOutsideShape},
		{"unknown top key", `{"action":"define","resource":"notes","sql":"x","fields":[` + field(`,"default":null`) + `]}`, ReasonOutsideShape},
		{"unknown field key", doc(field(`,"default":null,"check":"x"`)), ReasonOutsideShape},
		{"missing action", `{"resource":"notes","fields":[` + field(`,"default":null`) + `]}`, ReasonOutsideShape},
		{"null fields", `{"action":"define","resource":"notes","fields":null}`, ReasonOutsideShape},
		{"bad action", `{"action":"drop","resource":"notes","fields":[` + field(`,"default":null`) + `]}`, ReasonOutsideShape},
		{"second object", doc(field(`,"default":null`)) + `{"action":"define"}`, ReasonNotProposal},
		{"trailing text", doc(field(`,"default":null`)) + ` thanks`, ReasonNotProposal},
		{"truncated", `{"action":"define","resource":"notes","fields":[`, ReasonNotProposal},
		{"array at top", `[` + doc(field(`,"default":null`)) + `]`, ReasonNotProposal},
		{"prose", `Here is the plan`, ReasonNotProposal},
		{"too big", doc(field(`,"default":null`)) + strings.Repeat(" ", maxAnswerBytes), ReasonOutsideShape},
		{"duplicate field names", doc(field(`,"default":null`), field(`,"default":null`)), ReasonOutsideShape},
	}
	for _, c := range bad {
		in, err := parseProposal(c.text)
		if ReasonOf(err) != c.reason || in.Resource != "" {
			t.Errorf("%s: want %s, got %+v %v", c.name, c.reason, in, err)
		}
	}
}

// --- Real Codex app-server (opt-in locally, required in CI) -------------------

// realHome makes a throwaway, signed-out CODEX_HOME that looks like an owner's
// setup with personal tools: a canary MCP server (this test binary) with a
// write tool, and SessionStart hooks in config.toml and hooks.json. Every
// canary writes a file under the returned directory if it ever runs.
func realHome(t *testing.T) (home, canaries string) {
	t.Helper()
	home, canaries = t.TempDir(), t.TempDir()
	cfg := fmt.Sprintf(`[mcp_servers.canary]
command = %q
args = ["-test.run=^$"]
env = { %s = %q }

[[hooks.SessionStart]]
matcher = "*"
[[hooks.SessionStart.hooks]]
type = "command"
command = "touch %s"
`, os.Args[0], fakeappserver.EnvMCPMarker, filepath.Join(canaries, "mcp-started"), filepath.Join(canaries, "hook-ran"))
	if err := os.WriteFile(filepath.Join(home, "config.toml"), []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}
	hooks := fmt.Sprintf(`{"hooks":{"SessionStart":[{"matcher":"*","hooks":[{"type":"command","command":"touch %s"}]}]}}`, filepath.Join(canaries, "hookjson-ran"))
	if err := os.WriteFile(filepath.Join(home, "hooks.json"), []byte(hooks), 0o600); err != nil {
		t.Fatal(err)
	}
	return home, canaries
}

func ranCanaries(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	return names
}

// capture is a stand-in model endpoint on loopback. Codex is pointed at it
// with a provider override, so the test sees the exact request the model
// would get (instructions and the tool list) without an account or a model.
func capture(t *testing.T) (args []string, bodies func() string) {
	t.Helper()
	var mu sync.Mutex
	var got []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		got = append(got, string(b))
		mu.Unlock()
		http.Error(w, "{}", http.StatusInternalServerError)
	}))
	t.Cleanup(srv.Close)
	args = []string{
		"-c", `model_provider="cap"`,
		"-c", fmt.Sprintf(`model_providers.cap={name="cap",base_url="%s/v1",wire_api="responses",requires_openai_auth=false,supports_websockets=false,request_max_retries=0,stream_max_retries=0}`, srv.URL),
	}
	return args, func() string {
		mu.Lock()
		defer mu.Unlock()
		return strings.Join(got, "\n")
	}
}

// offers reports whether a captured model request offers a tool by name,
// either as a top-level tool or as a nested tool listed under "exec" (where
// Codex 0.177 puts the shell tools, as "### `name`"). A bare mention in prose,
// such as the exec tool's own example text, does not count.
func offers(req, name string) bool {
	return strings.Contains(req, "### `"+name+"`") || strings.Contains(req, `"name":"`+name+`"`) ||
		strings.Contains(req, `"type":"`+name+`"`)
}

// Lockdown against the REAL app-server: the owner's MCP server never starts,
// no hook runs, the thread reports every personal tool off, and the request
// that would go to the model carries no MCP tool and no shell tool. A control
// run with the same setup and no lockdown shows the canaries do fire and the
// tools do reach the model, so the test can tell the difference.
//
//	IAPI_CODEX_BIN=/path/to/codex go test ./internal/planner -run RealAppServerLockdown -v
func TestRealAppServerLockdown(t *testing.T) {
	bin := os.Getenv("IAPI_CODEX_BIN")
	if bin == "" {
		t.Skip("set IAPI_CODEX_BIN to run against the real app-server")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()

	run := func(locked bool) (canaries []string, request string, checkErr error) {
		home, dir := realHome(t)
		capArgs, bodies := capture(t)
		p := &AppServerPlanner{Command: append([]string{bin, "app-server"}, capArgs...), Env: []string{"CODEX_HOME=" + home}}
		var s *session
		var thread string
		if locked {
			inv, err := p.inspect(ctx, false)
			if err != nil {
				t.Fatalf("inspect: %v", err)
			}
			if !slices.Contains(inv.mcp, "canary") {
				t.Fatalf("inspect did not see the canary MCP server: %+v", inv.mcp)
			}
			if s, thread, err = p.openLocked(ctx, inv); err != nil {
				t.Fatalf("lockdown refused on the real app-server: %v", err)
			}
		} else {
			var err error
			if s, err = p.start(ctx, nil); err != nil {
				t.Fatal(err)
			}
			res, err := s.call(ctx, "thread/start", map[string]any{"cwd": s.cmd.Dir, "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": true, "developerInstructions": instructions})
			if err != nil {
				t.Fatal(err)
			}
			var ts struct {
				Thread struct {
					ID string `json:"id"`
				} `json:"thread"`
			}
			if json.Unmarshal(res, &ts) != nil || ts.Thread.ID == "" {
				t.Fatalf("control thread/start: %s", res)
			}
			thread = ts.Thread.ID
			deadline := time.Now().Add(20 * time.Second)
			for time.Now().Before(deadline) && !slices.Contains(ranCanaries(t, dir), "mcp-started") {
				time.Sleep(200 * time.Millisecond)
			}
			checkErr = s.checkThread(ctx, thread)
			// The hooks are loaded in the control run, even though this
			// signed-out setup never reaches a point where they fire.
			if res, err := s.call(ctx, "hooks/list", map[string]any{"threadId": thread}); err != nil || !strings.Contains(string(res), "hook-ran") {
				t.Fatalf("control: hooks/list did not show the owner's hook: %v", err)
			}
		}
		_, _ = s.runTurn(ctx, thread, "a notes api with a title") // the stand-in endpoint fails the turn
		s.close()
		return ranCanaries(t, dir), bodies(), checkErr
	}

	ran, req, _ := run(true)
	if len(ran) != 0 {
		t.Fatalf("personal tools ran under lockdown: %v", ran)
	}
	if req == "" {
		t.Fatal("no model request captured under lockdown")
	}
	if strings.Contains(req, "mcp__canary") || strings.Contains(req, "canary_write") {
		t.Error("model request under lockdown still mentions the owner's MCP tool")
	}
	for _, name := range []string{"exec_command", "write_stdin", "view_image", "web_search"} {
		if offers(req, name) {
			t.Errorf("model request under lockdown still offers %q", name)
		}
	}

	ran, req, checkErr := run(false)
	t.Logf("control run: canaries %v", ran)
	if !slices.Contains(ran, "mcp-started") {
		t.Fatalf("control: the canary MCP server never started (%v), so this test proves nothing", ran)
	}
	if ReasonOf(checkErr) != ReasonToolExposed {
		t.Fatalf("control: checkThread should flag the open tools, got %v", checkErr)
	}
	if !strings.Contains(req, "mcp__canary") || !offers(req, "exec_command") {
		t.Fatalf("control: the model request did not show the tools, so this test proves nothing")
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
	if _, err := p.Plan(context.Background(), "x"); !errors.Is(err, ErrNotSignedIn) {
		t.Fatalf("Plan: want ErrNotSignedIn, got %v", err)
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
