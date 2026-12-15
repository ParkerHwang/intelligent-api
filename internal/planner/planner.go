// Package planner turns a request from the user's local Codex into a
// structured intent. The planner only proposes; the engine decides.
package planner

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"

	"github.com/ParkerHwang/intelligent-api/internal/contract"
)

// Intent is what a planner hands to the engine.
type Intent struct {
	// Action is "define" (the request describes a whole resource) or
	// "add_fields" (the request names fields to add to a resource).
	Action   string           `json:"action"`
	Resource string           `json:"resource"`
	Fields   []contract.Field `json:"fields"`
	// Planner names who produced the intent, so evidence never hides a mock.
	Planner string `json:"planner"`
}

// Planner is the seam where the server-side AI plugs in.
type Planner interface {
	Name() string
	Plan(ctx context.Context, request string) (Intent, error)
}

// ---------------------------------------------------------------------------
// MOCK planner.
//
// MockPlanner is a deterministic text parser. It is NOT a model and it does not
// call OpenAI. It exists so the engine (contract rules, reuse detection, DB
// changes, restore) can be tested end to end without anyone signing in.
//
// Grammar (English only):
//   create|make|build <resource> [api] with <field>, <field>, ...
//   add <field>, <field> to <resource>
//   <field> = name[:type][!][=default]   (type defaults to string, ! = required)
// ---------------------------------------------------------------------------

type MockPlanner struct{}

func (MockPlanner) Name() string { return "mock (deterministic parser, no model)" }

var (
	defineRe = regexp.MustCompile(`^(?i)(?:create|make|build)\s+(?:an?\s+)?([a-z][a-z0-9_]*)\s+(?:api\s+)?with\s+(.+)$`)
	addRe    = regexp.MustCompile(`^(?i)add\s+(.+?)\s+to\s+([a-z][a-z0-9_]*)(?:\s+api)?$`)
)

func (m MockPlanner) Plan(_ context.Context, request string) (Intent, error) {
	r := strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(request), "."))
	if g := defineRe.FindStringSubmatch(r); g != nil {
		fields, err := parseFields(g[2])
		if err != nil {
			return Intent{}, err
		}
		return Intent{Action: "define", Resource: strings.ToLower(g[1]), Fields: fields, Planner: m.Name()}, nil
	}
	if g := addRe.FindStringSubmatch(r); g != nil {
		fields, err := parseFields(g[1])
		if err != nil {
			return Intent{}, err
		}
		return Intent{Action: "add_fields", Resource: strings.ToLower(g[2]), Fields: fields, Planner: m.Name()}, nil
	}
	return Intent{}, fmt.Errorf("mock planner cannot read %q; use \"create <resource> with a, b:int\" or \"add c:bool=false to <resource>\"", request)
}

func parseFields(list string) ([]contract.Field, error) {
	list = strings.ReplaceAll(list, " and ", ", ")
	var out []contract.Field
	for _, raw := range strings.Split(list, ",") {
		raw = strings.TrimSpace(raw)
		if raw == "" {
			continue
		}
		f := contract.Field{Type: contract.TypeString}
		if i := strings.Index(raw, "="); i >= 0 {
			d := strings.TrimSpace(raw[i+1:])
			f.Default = &d
			raw = strings.TrimSpace(raw[:i])
		}
		if strings.HasSuffix(raw, "!") {
			f.Required = true
			raw = strings.TrimSuffix(raw, "!")
		}
		if i := strings.Index(raw, ":"); i >= 0 {
			f.Type = contract.FieldType(strings.ToLower(strings.TrimSpace(raw[i+1:])))
			raw = raw[:i]
		}
		f.Name = strings.ToLower(strings.TrimSpace(raw))
		out = append(out, f)
	}
	if len(out) == 0 {
		return nil, errors.New("no fields named")
	}
	return out, nil
}

// ---------------------------------------------------------------------------
// Real planner: NOT WIRED IN THIS DEMO.
//
// The real path, per OpenAI's Sign in with ChatGPT (SIWC) docs for open-source
// apps, is: the owner signs in on their own computer, the app keeps the
// credential file in owner-only storage, starts `codex app-server` as a child
// process with ACCESS_TOKEN set from that file, and talks JSON over stdio.
// This demo never reads, copies or asks for a token, so CodexPlanner always
// refuses. Wiring it is a separate step that the owner runs and signs in to.
// ---------------------------------------------------------------------------

// ErrNotSignedIn is returned until a real SIWC sign-in is wired.
var ErrNotSignedIn = errors.New("codex planner not wired: needs the owner's own Sign in with ChatGPT on the server computer (not done in this demo)")

type CodexPlanner struct{}

func (CodexPlanner) Name() string { return "codex app-server via SIWC (not wired)" }

func (CodexPlanner) Plan(context.Context, string) (Intent, error) {
	return Intent{}, ErrNotSignedIn
}
