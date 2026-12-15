package planner

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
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
// The model only returns a STRUCTURED PROPOSAL. The turn runs in an empty
// temporary directory with a read-only sandbox, no approvals and an ephemeral
// thread, constrained by an output JSON Schema. Plan fails, and nothing is
// proposed, if the app-server is missing, signed out, not a ChatGPT account,
// asks the client for anything, runs a tool, fails the turn, times out, or
// returns anything that is not exactly one object matching the schema. Even a
// valid proposal is only stored as pending; the engine's own policy and the
// owner's apply call decide whether anything changes.
// ---------------------------------------------------------------------------

// ErrNotSignedIn means the app-server has no ChatGPT sign-in.
var ErrNotSignedIn = errors.New("codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT")

// ErrPlanner wraps every other app-server failure.
var ErrPlanner = errors.New("codex app-server planner failed")

// AppServerPlanner is the real planner. The zero value runs `codex app-server`
// from PATH with a 2-minute limit.
type AppServerPlanner struct {
	Command []string      // default: codex app-server
	Env     []string      // extra environment, appended to the server's own
	Timeout time.Duration // default: 2 minutes per request
	Model   string        // optional model override
}

func (p *AppServerPlanner) Name() string {
	return "codex app-server (owner's own Sign in with ChatGPT)"
}

// Proposal schema the model must fill. Strict: every key required, no extras.
var proposalSchema = json.RawMessage(`{
  "type": "object",
  "additionalProperties": false,
  "required": ["action", "resource", "fields"],
  "properties": {
    "action": {"type": "string", "enum": ["define", "add_fields"]},
    "resource": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,39}$"},
    "fields": {
      "type": "array", "minItems": 1, "maxItems": 40,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["name", "type", "required", "default"],
        "properties": {
          "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,39}$"},
          "type": {"type": "string", "enum": ["string", "text", "int", "bool", "timestamp"]},
          "required": {"type": "boolean"},
          "default": {"type": ["string", "null"]}
        }
      }
    }
  }
}`)

const instructions = `You are the backend planner for intelligent-api, a personal backend.
Turn the user's request into ONE proposal object matching the output schema.
- "define": the request describes a whole resource (its fields).
- "add_fields": the request asks to add fields to an existing resource.
Use lowercase snake_case names. Do not include "id" or "created_at".
Do not run commands, read files, browse, or call tools. Answer with the JSON object only.`

// Plan asks the app-server for a structured proposal.
func (p *AppServerPlanner) Plan(ctx context.Context, request string) (Intent, error) {
	timeout := p.Timeout
	if timeout == 0 {
		timeout = 2 * time.Minute
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	s, err := p.start(ctx)
	if err != nil {
		return Intent{}, err
	}
	defer s.close()

	if err := s.signedIn(ctx); err != nil {
		return Intent{}, err
	}
	text, err := s.turn(ctx, request, p.Model)
	if err != nil {
		return Intent{}, err
	}
	in, err := parseProposal(text)
	if err != nil {
		return Intent{}, fmt.Errorf("%w: %v", ErrPlanner, err)
	}
	in.Planner = p.Name()
	return in, nil
}

// CheckSignIn only asks whether a ChatGPT account is signed in.
func (p *AppServerPlanner) CheckSignIn(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	s, err := p.start(ctx)
	if err != nil {
		return err
	}
	defer s.close()
	return s.signedIn(ctx)
}

func parseProposal(text string) (Intent, error) {
	var raw struct {
		Action   string `json:"action"`
		Resource string `json:"resource"`
		Fields   []struct {
			Name     *string `json:"name"`
			Type     *string `json:"type"`
			Required *bool   `json:"required"`
			Default  *string `json:"default"`
		} `json:"fields"`
	}
	dec := json.NewDecoder(strings.NewReader(text))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&raw); err != nil {
		return Intent{}, fmt.Errorf("final message is not a proposal object: %v", err)
	}
	if dec.More() {
		return Intent{}, errors.New("final message has more than one JSON value")
	}
	if raw.Action != "define" && raw.Action != "add_fields" {
		return Intent{}, fmt.Errorf("unknown action %q", raw.Action)
	}
	if len(raw.Fields) == 0 {
		return Intent{}, errors.New("proposal has no fields")
	}
	in := Intent{Action: raw.Action, Resource: raw.Resource}
	for i, f := range raw.Fields {
		if f.Name == nil || f.Type == nil || f.Required == nil {
			return Intent{}, fmt.Errorf("field %d is missing name, type or required", i)
		}
		cf := contract.Field{Name: *f.Name, Type: contract.FieldType(*f.Type), Required: *f.Required, Default: f.Default}
		in.Fields = append(in.Fields, cf)
	}
	// Same validation as any contract, so a bad type or name never reaches the engine.
	if err := (contract.Contract{Resource: in.Resource, Version: 1, Fields: in.Fields}).Validate(); err != nil {
		return Intent{}, err
	}
	return in, nil
}

// --- JSON-RPC session -------------------------------------------------------

type rpcMsg struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params json.RawMessage `json:"params,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  *struct {
		Message string `json:"message"`
	} `json:"error,omitempty"`
}

type session struct {
	cmd     *exec.Cmd
	stdin   io.WriteCloser
	msgs    chan rpcMsg
	readErr chan error
	stderr  *tailBuffer
	done    chan struct{}
	nextID  int
	mu      sync.Mutex
}

func (p *AppServerPlanner) start(ctx context.Context) (*session, error) {
	argv := p.Command
	if len(argv) == 0 {
		argv = []string{"codex", "app-server"}
	}
	dir, err := os.MkdirTemp("", "iapi-planner-")
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPlanner, err)
	}
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), p.Env...)
	cmd.WaitDelay = 2 * time.Second
	s := &session{cmd: cmd, msgs: make(chan rpcMsg, 64), readErr: make(chan error, 1), done: make(chan struct{}), stderr: &tailBuffer{max: 4096}}
	cmd.Stderr = s.stderr
	if s.stdin, err = cmd.StdinPipe(); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPlanner, err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPlanner, err)
	}
	if err := cmd.Start(); err != nil {
		os.RemoveAll(dir)
		return nil, fmt.Errorf("%w: cannot start %q: %v", ErrPlanner, argv[0], err)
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
	go func() { <-ctx.Done(); os.RemoveAll(dir) }()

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
	if err := s.write(m); err != nil {
		return fmt.Errorf("%w: write %s: %v", ErrPlanner, method, err)
	}
	return nil
}

// errServerAsked is set when the app-server asks the client for anything
// (approval, input, a tool call, a token). We never grant it.
var errServerAsked = errors.New("app-server asked the client for approval or input; refused")

// next returns the next message. Server requests are refused at once and
// reported, because a proposal-only turn should never need them.
func (s *session) next(ctx context.Context) (rpcMsg, error) {
	select {
	case m := <-s.msgs:
		if len(m.ID) > 0 && m.Method != "" {
			_ = s.write(map[string]any{"id": m.ID, "error": map[string]any{"code": -32601, "message": "intelligent-api does not grant " + m.Method}})
			return m, fmt.Errorf("%w: %w (%s)", ErrPlanner, errServerAsked, m.Method)
		}
		return m, nil
	case err := <-s.readErr:
		return rpcMsg{}, fmt.Errorf("%w: app-server exited (%v) %s", ErrPlanner, err, s.stderr.String())
	case <-ctx.Done():
		return rpcMsg{}, fmt.Errorf("%w: %v", ErrPlanner, ctx.Err())
	}
}

func (s *session) call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	s.nextID++
	id := s.nextID
	if err := s.write(map[string]any{"id": id, "method": method, "params": params}); err != nil {
		return nil, fmt.Errorf("%w: write %s: %v", ErrPlanner, method, err)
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
		if m.Error != nil {
			return nil, fmt.Errorf("%w: %s: %s", ErrPlanner, method, m.Error.Message)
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
	if err := json.Unmarshal(res, &r); err != nil {
		return fmt.Errorf("%w: account/read: %v", ErrPlanner, err)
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
	"imageGeneration": true, "subAgentActivity": true,
}

func (s *session) turn(ctx context.Context, request, model string) (string, error) {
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
	if err := json.Unmarshal(res, &ts); err != nil || ts.Thread.ID == "" {
		return "", fmt.Errorf("%w: thread/start gave no thread id", ErrPlanner)
	}
	if _, err := s.call(ctx, "turn/start", map[string]any{
		"threadId":     ts.Thread.ID,
		"input":        []any{map[string]any{"type": "text", "text": request}},
		"outputSchema": proposalSchema,
	}); err != nil {
		return "", err
	}
	var final string
	for {
		m, err := s.next(ctx)
		if err != nil {
			return "", err
		}
		switch m.Method {
		case "item/completed":
			var n struct {
				ThreadID string `json:"threadId"`
				Item     struct {
					Type string `json:"type"`
					Text string `json:"text"`
				} `json:"item"`
			}
			if json.Unmarshal(m.Params, &n) != nil || n.ThreadID != ts.Thread.ID {
				continue
			}
			if actingItems[n.Item.Type] {
				return "", fmt.Errorf("%w: model used a tool (%s) during a proposal-only turn", ErrPlanner, n.Item.Type)
			}
			if n.Item.Type == "agentMessage" {
				final = n.Item.Text
			}
		case "turn/completed":
			var n struct {
				ThreadID string `json:"threadId"`
				Turn     struct {
					Status string `json:"status"`
					Error  *struct {
						Message string `json:"message"`
					} `json:"error"`
				} `json:"turn"`
			}
			if json.Unmarshal(m.Params, &n) != nil || n.ThreadID != ts.Thread.ID {
				continue
			}
			if n.Turn.Status != "completed" {
				msg := n.Turn.Status
				if n.Turn.Error != nil {
					msg += ": " + n.Turn.Error.Message
				}
				return "", fmt.Errorf("%w: turn %s", ErrPlanner, msg)
			}
			if final == "" {
				return "", fmt.Errorf("%w: turn completed without an answer", ErrPlanner)
			}
			return final, nil
		case "error":
			var n struct {
				Error struct {
					Message string `json:"message"`
				} `json:"error"`
				WillRetry bool `json:"willRetry"`
			}
			_ = json.Unmarshal(m.Params, &n)
			if !n.WillRetry {
				return "", fmt.Errorf("%w: app-server error: %s", ErrPlanner, n.Error.Message)
			}
		}
	}
}

type tailBuffer struct {
	mu  sync.Mutex
	b   []byte
	max int
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.b = append(t.b, p...)
	if len(t.b) > t.max {
		t.b = t.b[len(t.b)-t.max:]
	}
	return len(p), nil
}

func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	if len(t.b) == 0 {
		return ""
	}
	return "stderr: " + strings.TrimSpace(string(t.b))
}
