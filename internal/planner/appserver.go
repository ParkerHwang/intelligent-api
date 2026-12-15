package planner

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/ParkerHwang/intelligent-api/internal/contract"
)

// ---------------------------------------------------------------------------
// Real planner: Codex app-server, signed in by the owner.
//
// AppServerPlanner starts the owner's own `codex app-server` as a child
// process and talks JSON-RPC (protocol v2) over stdio. Sign-in is whatever
// the owner already did with `codex login` (Sign in with ChatGPT) on this
// computer. This code never reads, copies, passes or stores a token or an
// auth file; it only asks the app-server `account/read` whether a ChatGPT
// account is signed in.
//
// The owner's Codex may also hold personal, write-capable tools: MCP servers,
// plugins, hooks, connected apps, browser or computer use. A proposal-only
// session must not have them at all, not just refuse them after the fact. So
// every request runs in two app-server processes:
//
//  1. inspect: hooks, plugins and apps off; no thread is ever started, so no
//     MCP server or hook runs. It checks the sign-in and reads which features
//     this Codex build has and the names of the owner's MCP servers.
//  2. locked: a fresh process started with every tool feature this build has
//     turned off (--disable), web search off, and each MCP server disabled
//     (-c mcp_servers.<name>.enabled=false). Before any turn it checks that
//     all of that took effect (feature list, effective config, and for the
//     thread itself: MCP status, hooks, apps, plugins). If anything is still
//     on, it stops without starting a turn.
//
// The turn itself runs in an empty temporary directory with a read-only
// sandbox, no approvals and an ephemeral thread, constrained by an output
// JSON Schema. Any server request is refused; any tool item is interrupted
// and fails the request. The child process gets an allowlisted environment
// only, so database URLs and admin tokens are never inherited.
//
// Errors carry fixed reason codes only: nothing from the app-server's stderr,
// its error messages or the model's text ever reaches an error string.
// ---------------------------------------------------------------------------

// ErrNotSignedIn means the app-server has no ChatGPT sign-in.
var ErrNotSignedIn = errors.New("codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT")

// ErrPlanner matches every other app-server failure (see Error.Reason).
var ErrPlanner = errors.New("codex app-server planner failed")

// Error is a planner failure with a fixed reason code.
type Error struct{ Reason string }

func (e *Error) Error() string        { return "codex app-server planner failed: " + e.Reason }
func (e *Error) Is(target error) bool { return target == ErrPlanner }

// Fixed reason codes. Nothing else is ever put in a planner error.
const (
	ReasonStart        = "app_server_not_started"
	ReasonExited       = "app_server_exited"
	ReasonTimeout      = "timed_out"
	ReasonProtocol     = "protocol_error"
	ReasonServerAsked  = "server_request_refused"
	ReasonLockdown     = "lockdown_unavailable"
	ReasonToolExposed  = "user_tool_still_enabled"
	ReasonToolUsed     = "tool_used_in_turn"
	ReasonTurnFailed   = "turn_failed"
	ReasonNoAnswer     = "no_answer"
	ReasonNotProposal  = "not_a_proposal"
	ReasonOutsideShape = "proposal_outside_schema"
)

func fail(reason string) error { return &Error{Reason: reason} }

// ReasonOf returns the fixed reason code of a planner error, or "".
func ReasonOf(err error) string {
	var e *Error
	if errors.As(err, &e) {
		return e.Reason
	}
	return ""
}

// AppServerPlanner is the real planner. The zero value runs `codex app-server`
// from PATH with a 2-minute limit.
type AppServerPlanner struct {
	Command []string      // default: codex app-server
	Env     []string      // extra environment (secrets are still filtered out)
	Timeout time.Duration // default: 2 minutes per request
	Model   string        // optional model override
	// Logf gets one line per Plan call with each step's duration and the
	// fixed outcome (see trace). Default: log.Printf.
	Logf func(format string, args ...any)
	now  func() time.Time // tests only
}

// DefaultTimeout is the limit for one whole Plan call (both processes and
// the model turn) when AppServerPlanner.Timeout is zero.
const DefaultTimeout = 2 * time.Minute

func (p *AppServerPlanner) Name() string {
	return "codex app-server (owner's own Sign in with ChatGPT)"
}

// Limits shared by the output schema and parseProposal.
const (
	maxFields       = 40
	maxDefaultChars = 200
	maxAnswerBytes  = 64 << 10
)

// Proposal schema the model must fill. Strict: every key required, no extras.
var proposalSchema = json.RawMessage(fmt.Sprintf(`{
  "type": "object",
  "additionalProperties": false,
  "required": ["action", "resource", "fields"],
  "properties": {
    "action": {"type": "string", "enum": ["define", "add_fields"]},
    "resource": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,39}$"},
    "fields": {
      "type": "array", "minItems": 1, "maxItems": %d,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["name", "type", "required", "default"],
        "properties": {
          "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,39}$"},
          "type": {"type": "string", "enum": ["string", "text", "int", "bool", "timestamp"]},
          "required": {"type": "boolean"},
          "default": {"type": ["string", "null"], "maxLength": %d}
        }
      }
    }
  }
}`, maxFields, maxDefaultChars))

const instructions = `You are the backend planner for intelligent-api, a personal backend.
Turn the user's request into ONE proposal object matching the output schema.
- "define": the request describes a whole resource (its fields).
- "add_fields": the request asks to add fields to an existing resource.
Use lowercase snake_case names. Do not include "id" or "created_at".
Do not run commands, read files, browse, or call tools. Answer with the JSON object only.`

// Plan asks the app-server for a structured proposal.
// It never retries by itself: a failed call stores nothing, and the caller
// decides whether to send the request again.
func (p *AppServerPlanner) Plan(ctx context.Context, request string) (in Intent, err error) {
	timeout := p.Timeout
	if timeout == 0 {
		timeout = DefaultTimeout
	}
	parent := ctx
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	tr := newTrace(p.now)
	defer func() {
		logf := p.Logf
		if logf == nil {
			logf = log.Printf
		}
		logf("%s", tr.line(result(parent, err), timeout))
	}()

	tr.enter(phaseInspect)
	inv, err := p.inspect(ctx, true)
	if err != nil {
		return Intent{}, err
	}
	tr.enter(phaseOpen)
	s, threadID, err := p.openLocked(ctx, inv)
	if err != nil {
		return Intent{}, err
	}
	defer s.close()
	tr.enter(phaseTurn)
	s.tr = tr
	text, err := s.runTurn(ctx, threadID, request)
	s.tr = nil
	if err != nil {
		return Intent{}, err
	}
	tr.enter(phaseParse)
	in, err = parseProposal(text)
	if err != nil {
		return Intent{}, err
	}
	in.Planner = p.Name()
	return in, nil
}

// CheckSignIn only asks whether a ChatGPT account is signed in. It starts no
// thread, so no MCP server or hook runs.
func (p *AppServerPlanner) CheckSignIn(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	s, err := p.start(ctx, inspectArgs())
	if err != nil {
		return err
	}
	defer s.close()
	return s.signedIn(ctx)
}

// --- Lockdown ----------------------------------------------------------------

// Features that must exist in this Codex build and be turned off; without
// them there is no way to keep the owner's hooks, plugins and apps out.
var requiredOff = []string{"hooks", "plugins", "apps"}

// Tool features turned off whenever this Codex build has them.
var offIfPresent = []string{
	"agent_message_board", "agent_message_board_mcp", "browser_use",
	"browser_use_external", "browser_use_full_cdp_access", "code_mode",
	"code_mode_host", "computer_use", "config_tools", "enable_mcp_apps",
	"external_agent_memory_import", "goals", "image_generation",
	"in_app_browser", "in_app_local_automation", "js_repl", "memories",
	"multi_agent", "multi_agent_v2", "plugin_sharing", "recommended_plugins",
	"remote_plugin", "request_permissions_tool", "shell_tool",
	"skill_mcp_dependency_install", "sleep_tool", "standalone_web_search",
	"tool_suggest", "view_image", "workspace_dependencies",
}

// MCP server names we can disable by a -c key path without quoting.
var mcpName = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

func inspectArgs() []string {
	var a []string
	for _, f := range requiredOff {
		a = append(a, "--disable", f)
	}
	return a
}

type inventory struct {
	features map[string]bool // feature name -> enabled
	mcp      []string        // configured MCP server names
}

// lockdown returns the locked process's arguments and the features it turns off.
func (inv inventory) lockdown() (args, off []string, err error) {
	for _, f := range requiredOff {
		if _, ok := inv.features[f]; !ok {
			return nil, nil, fail(ReasonLockdown)
		}
		off = append(off, f)
	}
	for _, f := range offIfPresent {
		if _, ok := inv.features[f]; ok {
			off = append(off, f)
		}
	}
	for _, f := range off {
		args = append(args, "--disable", f)
	}
	args = append(args, "-c", `web_search="disabled"`)
	for _, n := range inv.mcp {
		if !mcpName.MatchString(n) {
			return nil, nil, fail(ReasonLockdown)
		}
		args = append(args, "-c", "mcp_servers."+n+".enabled=false")
	}
	return args, off, nil
}

// inspect runs the first, thread-less process.
func (p *AppServerPlanner) inspect(ctx context.Context, requireSignIn bool) (inventory, error) {
	s, err := p.start(ctx, inspectArgs())
	if err != nil {
		return inventory{}, err
	}
	defer s.close()
	if requireSignIn {
		if err := s.signedIn(ctx); err != nil {
			return inventory{}, err
		}
	}
	var inv inventory
	if inv.features, err = s.features(ctx); err != nil {
		return inventory{}, err
	}
	servers, err := s.mcpConfig(ctx)
	if err != nil {
		return inventory{}, err
	}
	for n := range servers {
		inv.mcp = append(inv.mcp, n)
	}
	sort.Strings(inv.mcp)
	return inv, nil
}

// openLocked starts the locked process, checks the lockdown took effect and
// starts the proposal thread. Nothing has reached the model yet.
func (p *AppServerPlanner) openLocked(ctx context.Context, inv inventory) (*session, string, error) {
	args, off, err := inv.lockdown()
	if err != nil {
		return nil, "", err
	}
	s, err := p.start(ctx, args)
	if err != nil {
		return nil, "", err
	}
	threadID, err := s.lockedThread(ctx, off, p.Model)
	if err != nil {
		s.close()
		return nil, "", err
	}
	return s, threadID, nil
}

func (s *session) lockedThread(ctx context.Context, off []string, model string) (string, error) {
	// Process level: every feature we turned off reads as off.
	feats, err := s.features(ctx)
	if err != nil {
		return "", err
	}
	for _, f := range off {
		if on, ok := feats[f]; !ok || on {
			return "", fail(ReasonToolExposed)
		}
	}
	// Effective config: every MCP server is disabled.
	servers, err := s.mcpConfig(ctx)
	if err != nil {
		return "", err
	}
	for _, enabled := range servers {
		if enabled {
			return "", fail(ReasonToolExposed)
		}
	}

	tp := map[string]any{
		"cwd":                   s.cmd.Dir,
		"sandbox":               "read-only",
		"approvalPolicy":        "never",
		"ephemeral":             true,
		"developerInstructions": instructions,
	}
	if model != "" {
		tp["model"] = model
	}
	res, err := s.call(ctx, "thread/start", tp)
	if err != nil {
		return "", err
	}
	var ts struct {
		Thread struct {
			ID string `json:"id"`
		} `json:"thread"`
	}
	if json.Unmarshal(res, &ts) != nil || ts.Thread.ID == "" {
		return "", fail(ReasonProtocol)
	}
	if err := s.checkThread(ctx, ts.Thread.ID); err != nil {
		return "", err
	}
	return ts.Thread.ID, nil
}

// checkThread asks the thread itself what it has: no running MCP server or
// MCP tool, no hook, no app, no enabled plugin.
func (s *session) checkThread(ctx context.Context, threadID string) error {
	var cursor *string
	for page := 0; ; page++ {
		if page == 50 {
			return fail(ReasonProtocol)
		}
		params := map[string]any{"threadId": threadID, "detail": "toolsAndAuthOnly"}
		if cursor != nil {
			params["cursor"] = *cursor
		}
		res, err := s.call(ctx, "mcpServerStatus/list", params)
		if err != nil {
			return err
		}
		var r struct {
			Data []struct {
				RuntimeStatus *string                    `json:"runtimeStatus"`
				Tools         map[string]json.RawMessage `json:"tools"`
			} `json:"data"`
			NextCursor *string `json:"nextCursor"`
		}
		if json.Unmarshal(res, &r) != nil {
			return fail(ReasonProtocol)
		}
		for _, d := range r.Data {
			if d.RuntimeStatus == nil || *d.RuntimeStatus != "disabled" || len(d.Tools) > 0 {
				return fail(ReasonToolExposed)
			}
		}
		if r.NextCursor == nil || *r.NextCursor == "" {
			break
		}
		cursor = r.NextCursor
	}

	res, err := s.call(ctx, "hooks/list", map[string]any{"threadId": threadID})
	if err != nil {
		return err
	}
	var hooks struct {
		Data []struct {
			Hooks []json.RawMessage `json:"hooks"`
		} `json:"data"`
	}
	if json.Unmarshal(res, &hooks) != nil {
		return fail(ReasonProtocol)
	}
	for _, d := range hooks.Data {
		if len(d.Hooks) > 0 {
			return fail(ReasonToolExposed)
		}
	}

	res, err = s.call(ctx, "app/list", map[string]any{"threadId": threadID})
	if err != nil {
		return err
	}
	var apps struct {
		Data []json.RawMessage `json:"data"`
	}
	if json.Unmarshal(res, &apps) != nil {
		return fail(ReasonProtocol)
	}
	if len(apps.Data) > 0 {
		return fail(ReasonToolExposed)
	}

	res, err = s.call(ctx, "plugin/list", map[string]any{})
	if err != nil {
		return err
	}
	var plugins struct {
		Marketplaces []struct {
			Plugins []struct {
				Enabled bool `json:"enabled"`
			} `json:"plugins"`
		} `json:"marketplaces"`
	}
	if json.Unmarshal(res, &plugins) != nil {
		return fail(ReasonProtocol)
	}
	for _, m := range plugins.Marketplaces {
		for _, pl := range m.Plugins {
			if pl.Enabled {
				return fail(ReasonToolExposed)
			}
		}
	}
	return nil
}

// features lists this build's features and whether each is on.
func (s *session) features(ctx context.Context) (map[string]bool, error) {
	out := map[string]bool{}
	var cursor *string
	for page := 0; page < 50; page++ {
		params := map[string]any{"limit": 500}
		if cursor != nil {
			params["cursor"] = *cursor
		}
		res, err := s.call(ctx, "experimentalFeature/list", params)
		if err != nil {
			return nil, err
		}
		var r struct {
			Data []struct {
				Name    string `json:"name"`
				Enabled bool   `json:"enabled"`
			} `json:"data"`
			NextCursor *string `json:"nextCursor"`
		}
		if json.Unmarshal(res, &r) != nil {
			return nil, fail(ReasonProtocol)
		}
		for _, f := range r.Data {
			out[f.Name] = f.Enabled
		}
		if r.NextCursor == nil || *r.NextCursor == "" {
			return out, nil
		}
		cursor = r.NextCursor
	}
	return nil, fail(ReasonProtocol)
}

// mcpConfig returns each configured MCP server and whether it is enabled,
// from the effective config as seen from the session's working directory.
func (s *session) mcpConfig(ctx context.Context) (map[string]bool, error) {
	res, err := s.call(ctx, "config/read", map[string]any{"cwd": s.cmd.Dir})
	if err != nil {
		return nil, err
	}
	var r struct {
		Config struct {
			MCPServers map[string]struct {
				Enabled *bool `json:"enabled"`
			} `json:"mcp_servers"`
		} `json:"config"`
	}
	if json.Unmarshal(res, &r) != nil {
		return nil, fail(ReasonProtocol)
	}
	out := map[string]bool{}
	for n, c := range r.Config.MCPServers {
		out[n] = c.Enabled == nil || *c.Enabled
	}
	return out, nil
}

// --- Child environment -----------------------------------------------------

// Only these variables (and LC_*) are passed on from our own environment:
// what Codex needs to find the owner's login, a shell, locale, temp files and
// a proxy. Never a database URL, an admin token or an API key.
var envAllow = map[string]bool{
	"PATH": true, "HOME": true, "USER": true, "LOGNAME": true, "SHELL": true,
	"TMPDIR": true, "TMP": true, "TEMP": true, "LANG": true, "LANGUAGE": true, "TZ": true,
	"CODEX_HOME":  true,
	"HTTPS_PROXY": true, "HTTP_PROXY": true, "NO_PROXY": true, "ALL_PROXY": true,
	"https_proxy": true, "http_proxy": true, "no_proxy": true, "all_proxy": true,
	"SSL_CERT_FILE": true, "SSL_CERT_DIR": true,
	"XDG_CONFIG_HOME": true, "XDG_DATA_HOME": true, "XDG_CACHE_HOME": true, "XDG_STATE_HOME": true,
	"XDG_RUNTIME_DIR": true, "DBUS_SESSION_BUS_ADDRESS": true,
	"SYSTEMROOT": true, "USERPROFILE": true, "APPDATA": true, "LOCALAPPDATA": true,
}

// envDenied names are never passed, even when listed in AppServerPlanner.Env.
func envDenied(key string) bool {
	k := strings.ToUpper(key)
	switch {
	case strings.HasPrefix(k, "IAPI_"), strings.HasPrefix(k, "PG"):
		return true
	case strings.Contains(k, "DATABASE_URL"), strings.Contains(k, "TOKEN"),
		strings.Contains(k, "SECRET"), strings.Contains(k, "PASSWORD"),
		strings.HasSuffix(k, "API_KEY"):
		return true
	}
	return false
}

// childEnv builds the app-server's environment: allowlisted names from base,
// then extra, both minus denied names.
func childEnv(base, extra []string) []string {
	var out []string
	seen := map[string]int{}
	add := func(kv string) {
		k, _, ok := strings.Cut(kv, "=")
		if !ok || k == "" || envDenied(k) {
			return
		}
		if i, dup := seen[k]; dup {
			out[i] = kv
			return
		}
		seen[k] = len(out)
		out = append(out, kv)
	}
	for _, kv := range base {
		k, _, _ := strings.Cut(kv, "=")
		if envAllow[k] || strings.HasPrefix(k, "LC_") {
			add(kv)
		}
	}
	for _, kv := range extra {
		add(kv)
	}
	return out
}

// --- Proposal parsing --------------------------------------------------------

// parseProposal accepts exactly one JSON object that matches proposalSchema:
// no duplicate keys at any level, no unknown keys, every required key present
// (including "default", which may be null), 1-40 fields, defaults of at most
// 200 characters, and nothing after the object.
func parseProposal(text string) (Intent, error) {
	if len(text) > maxAnswerBytes {
		return Intent{}, fail(ReasonOutsideShape)
	}
	if err := strictJSON(text); err != nil {
		return Intent{}, err
	}
	var raw struct {
		Action   *string `json:"action"`
		Resource *string `json:"resource"`
		Fields   *[]struct {
			Name     *string         `json:"name"`
			Type     *string         `json:"type"`
			Required *bool           `json:"required"`
			Default  json.RawMessage `json:"default"`
		} `json:"fields"`
	}
	dec := json.NewDecoder(strings.NewReader(text))
	dec.DisallowUnknownFields()
	if dec.Decode(&raw) != nil {
		return Intent{}, fail(ReasonOutsideShape)
	}
	if raw.Action == nil || raw.Resource == nil || raw.Fields == nil {
		return Intent{}, fail(ReasonOutsideShape)
	}
	if *raw.Action != "define" && *raw.Action != "add_fields" {
		return Intent{}, fail(ReasonOutsideShape)
	}
	if n := len(*raw.Fields); n < 1 || n > maxFields {
		return Intent{}, fail(ReasonOutsideShape)
	}
	in := Intent{Action: *raw.Action, Resource: *raw.Resource}
	for _, f := range *raw.Fields {
		// A missing "default" leaves Default empty; an explicit null is "null".
		if f.Name == nil || f.Type == nil || f.Required == nil || len(f.Default) == 0 {
			return Intent{}, fail(ReasonOutsideShape)
		}
		var def *string
		if string(bytes.TrimSpace(f.Default)) != "null" {
			var d string
			if json.Unmarshal(f.Default, &d) != nil || len([]rune(d)) > maxDefaultChars {
				return Intent{}, fail(ReasonOutsideShape)
			}
			def = &d
		}
		in.Fields = append(in.Fields, contract.Field{Name: *f.Name, Type: contract.FieldType(*f.Type), Required: *f.Required, Default: def})
	}
	// Same validation as any contract: names, types, reserved names, duplicate
	// fields and default values.
	if (contract.Contract{Resource: in.Resource, Version: 1, Fields: in.Fields}).Validate() != nil {
		return Intent{}, fail(ReasonOutsideShape)
	}
	return in, nil
}

// strictJSON checks text is exactly one JSON object with no duplicate keys at
// any depth and nothing but whitespace after it.
func strictJSON(text string) error {
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	tok, err := dec.Token()
	if err != nil || tok != json.Delim('{') {
		return fail(ReasonNotProposal)
	}
	if err := walkObject(dec, 1); err != nil {
		return err
	}
	if _, err := dec.Token(); err != io.EOF {
		return fail(ReasonNotProposal)
	}
	return nil
}

func walkValue(dec *json.Decoder, depth int) error {
	if depth > 16 {
		return fail(ReasonOutsideShape)
	}
	tok, err := dec.Token()
	if err != nil {
		return fail(ReasonNotProposal)
	}
	switch tok {
	case json.Delim('{'):
		return walkObject(dec, depth+1)
	case json.Delim('['):
		for dec.More() {
			if err := walkValue(dec, depth+1); err != nil {
				return err
			}
		}
		if _, err := dec.Token(); err != nil {
			return fail(ReasonNotProposal)
		}
	}
	return nil
}

// walkObject reads an object's members after its '{', and its closing '}'.
func walkObject(dec *json.Decoder, depth int) error {
	keys := map[string]bool{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return fail(ReasonNotProposal)
		}
		k, ok := tok.(string)
		if !ok {
			return fail(ReasonNotProposal)
		}
		if keys[k] {
			return fail(ReasonOutsideShape) // duplicate key
		}
		keys[k] = true
		if err := walkValue(dec, depth); err != nil {
			return err
		}
	}
	if _, err := dec.Token(); err != nil {
		return fail(ReasonNotProposal)
	}
	return nil
}

// --- JSON-RPC session -------------------------------------------------------

type rpcMsg struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params json.RawMessage `json:"params,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  json.RawMessage `json:"error,omitempty"`
}

type session struct {
	cmd     *exec.Cmd
	stdin   io.WriteCloser
	msgs    chan rpcMsg
	readErr chan error
	done    chan struct{}
	nextID  int
	mu      sync.Mutex
	tr      *trace // set during the turn only
}

func (p *AppServerPlanner) start(ctx context.Context, extraArgs []string) (*session, error) {
	argv := p.Command
	if len(argv) == 0 {
		argv = []string{"codex", "app-server"}
	}
	argv = append(append([]string{}, argv...), extraArgs...)
	dir, err := os.MkdirTemp("", "iapi-planner-")
	if err != nil {
		return nil, fail(ReasonStart)
	}
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = dir
	cmd.Env = childEnv(os.Environ(), p.Env)
	cmd.Stderr = nil // discarded: never put in an error, a log or a response
	cmd.WaitDelay = 2 * time.Second
	s := &session{cmd: cmd, msgs: make(chan rpcMsg, 64), readErr: make(chan error, 1), done: make(chan struct{})}
	if s.stdin, err = cmd.StdinPipe(); err != nil {
		os.RemoveAll(dir)
		return nil, fail(ReasonStart)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		os.RemoveAll(dir)
		return nil, fail(ReasonStart)
	}
	if err := cmd.Start(); err != nil {
		os.RemoveAll(dir)
		return nil, fail(ReasonStart)
	}
	go func() {
		sc := bufio.NewScanner(stdout)
		sc.Buffer(make([]byte, 1<<20), 8<<20)
		for sc.Scan() {
			var m rpcMsg
			if json.Unmarshal(sc.Bytes(), &m) == nil {
				select {
				case s.msgs <- m:
				case <-s.done:
					return
				}
			}
		}
		err := sc.Err()
		if err == nil {
			err = io.EOF
		}
		s.readErr <- err
	}()

	if _, err := s.call(ctx, "initialize", map[string]any{
		"clientInfo": map[string]any{"name": "intelligent_api", "title": "intelligent-api", "version": "0.1.0"},
	}); err != nil {
		s.close()
		return nil, err
	}
	if err := s.notify("initialized", nil); err != nil {
		s.close()
		return nil, err
	}
	return s, nil
}

func (s *session) close() {
	close(s.done)
	s.stdin.Close()
	_ = s.cmd.Process.Kill()
	_ = s.cmd.Wait()
	os.RemoveAll(s.cmd.Dir)
}

func (s *session) write(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	_, err = s.stdin.Write(append(b, '\n'))
	return err
}

func (s *session) notify(method string, params any) error {
	m := map[string]any{"method": method}
	if params != nil {
		m["params"] = params
	}
	if s.write(m) != nil {
		return fail(ReasonExited)
	}
	return nil
}

// next returns the next message. Server requests (approval, input, a tool
// call, a token) are refused at once and fail the request, because a
// proposal-only session should never need them.
func (s *session) next(ctx context.Context) (rpcMsg, error) {
	select {
	case m := <-s.msgs:
		if len(m.ID) > 0 && m.Method != "" {
			_ = s.write(map[string]any{"id": m.ID, "error": map[string]any{"code": -32601, "message": "intelligent-api does not grant this request"}})
			return m, fail(ReasonServerAsked)
		}
		if m.Method != "" {
			s.tr.event(m.Method)
		}
		return m, nil
	case <-s.readErr:
		return rpcMsg{}, fail(ReasonExited)
	case <-ctx.Done():
		return rpcMsg{}, fail(ReasonTimeout)
	}
}

func (s *session) call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	s.nextID++
	id := s.nextID
	if s.write(map[string]any{"id": id, "method": method, "params": params}) != nil {
		return nil, fail(ReasonExited)
	}
	want := []byte(fmt.Sprint(id))
	for {
		m, err := s.next(ctx)
		if err != nil {
			return nil, err
		}
		if m.Method != "" || !bytes.Equal(bytes.TrimSpace(m.ID), want) {
			continue // a notification while waiting; nothing in it matters yet
		}
		if len(m.Error) > 0 && string(m.Error) != "null" {
			return nil, fail(ReasonProtocol)
		}
		return m.Result, nil
	}
}

func (s *session) signedIn(ctx context.Context) error {
	res, err := s.call(ctx, "account/read", map[string]any{"refreshToken": false})
	if err != nil {
		return err
	}
	var r struct {
		Account *struct {
			Type string `json:"type"`
		} `json:"account"`
	}
	if json.Unmarshal(res, &r) != nil {
		return fail(ReasonProtocol)
	}
	if r.Account == nil || r.Account.Type != "chatgpt" {
		return ErrNotSignedIn
	}
	return nil
}

// Thread items that mean the model acted instead of only proposing.
var actingItems = map[string]bool{
	"commandExecution": true, "fileChange": true, "mcpToolCall": true,
	"dynamicToolCall": true, "collabAgentToolCall": true, "webSearch": true,
	"imageGeneration": true, "subAgentActivity": true, "imageView": true,
}

func (s *session) runTurn(ctx context.Context, threadID, request string) (string, error) {
	res, err := s.call(ctx, "turn/start", map[string]any{
		"threadId":     threadID,
		"input":        []any{map[string]any{"type": "text", "text": request}},
		"outputSchema": proposalSchema,
	})
	if err != nil {
		return "", err
	}
	var started struct {
		Turn struct {
			ID string `json:"id"`
		} `json:"turn"`
	}
	_ = json.Unmarshal(res, &started)
	interrupt := func() {
		if started.Turn.ID != "" {
			s.nextID++
			_ = s.write(map[string]any{"id": s.nextID, "method": "turn/interrupt", "params": map[string]any{"threadId": threadID, "turnId": started.Turn.ID}})
		}
	}
	var final string
	for {
		m, err := s.next(ctx)
		if err != nil {
			if ReasonOf(err) == ReasonServerAsked {
				interrupt()
			}
			return "", err
		}
		switch m.Method {
		case "item/started", "item/completed":
			var n struct {
				ThreadID string `json:"threadId"`
				Item     struct {
					Type string `json:"type"`
					Text string `json:"text"`
				} `json:"item"`
			}
			if json.Unmarshal(m.Params, &n) != nil || n.ThreadID != threadID {
				continue
			}
			if actingItems[n.Item.Type] {
				interrupt()
				return "", fail(ReasonToolUsed)
			}
			if m.Method == "item/completed" && n.Item.Type == "agentMessage" {
				final = n.Item.Text
			}
		case "turn/completed":
			var n struct {
				ThreadID string `json:"threadId"`
				Turn     struct {
					Status string `json:"status"`
				} `json:"turn"`
			}
			if json.Unmarshal(m.Params, &n) != nil || n.ThreadID != threadID {
				continue
			}
			if n.Turn.Status != "completed" {
				return "", fail(ReasonTurnFailed)
			}
			if final == "" {
				return "", fail(ReasonNoAnswer)
			}
			return final, nil
		case "error":
			var n struct {
				WillRetry bool `json:"willRetry"`
			}
			_ = json.Unmarshal(m.Params, &n)
			if !n.WillRetry {
				return "", fail(ReasonTurnFailed)
			}
			s.tr.retry()
		}
	}
}
