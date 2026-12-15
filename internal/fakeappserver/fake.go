// Package fakeappserver is a TEST DOUBLE for `codex app-server`. It is not a
// model and never talks to OpenAI. Tests re-run their own binary with
// IAPI_FAKE_APPSERVER_MODE set, and this package answers the same JSON-RPC
// lines the real app-server (protocol v2, Codex 0.177.x) would, with a fixed,
// scripted reply per mode. It also checks that the planner asked for the
// safe settings (read-only sandbox, no approvals, ephemeral thread, an output
// schema) and fails the turn if it did not.
package fakeappserver

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"time"
)

// EnvMode is the environment variable that switches a test binary into the
// fake app-server.
const EnvMode = "IAPI_FAKE_APPSERVER_MODE"

// Modes the fake knows.
const (
	OKDefine      = "ok_define"      // valid proposal: define notes(title!, body:text)
	OKAdd         = "ok_add"         // valid proposal: add priority:int=0 to notes
	SignedOut     = "signed_out"     // account/read -> no account
	APIKey        = "api_key"        // account/read -> API key, not ChatGPT
	NotJSON       = "not_json"       // final message is prose
	ExtraField    = "extra_field"    // final message has a field outside the schema
	BadType       = "bad_type"       // field type the server does not support
	ToolUse       = "tool_use"       // model ran a shell command during the turn
	ServerRequest = "server_request" // app-server asks the client for approval
	TurnFailed    = "turn_failed"    // turn ends with status failed
	Hang          = "hang"           // never finishes the turn
	Crash         = "crash"          // exits mid-turn
)

type msg struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params json.RawMessage `json:"params,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  json.RawMessage `json:"error,omitempty"`
}

// MaybeRun runs the fake and exits if EnvMode is set. Call it first in TestMain.
func MaybeRun() {
	mode := os.Getenv(EnvMode)
	if mode == "" {
		return
	}
	os.Exit(Run(mode, os.Stdin, os.Stdout))
}

// Run serves one planner session on in/out.
func Run(mode string, in io.Reader, out io.Writer) int {
	sc := bufio.NewScanner(in)
	sc.Buffer(make([]byte, 1<<20), 1<<20)
	enc := json.NewEncoder(out)
	send := func(v any) { _ = enc.Encode(v) }
	respond := func(id json.RawMessage, result any) { send(map[string]any{"id": id, "result": result}) }
	rpcErr := func(id json.RawMessage, text string) {
		send(map[string]any{"id": id, "error": map[string]any{"code": -32600, "message": text}})
	}
	notify := func(method string, params any) { send(map[string]any{"method": method, "params": params}) }

	threadID, turnID := "thr_fake", "turn_fake"
	for sc.Scan() {
		var m msg
		if err := json.Unmarshal(sc.Bytes(), &m); err != nil {
			fmt.Fprintln(os.Stderr, "fake: bad json:", err)
			return 2
		}
		switch m.Method {
		case "initialize":
			respond(m.ID, map[string]any{"userAgent": "fake-codex-app-server/0 (TEST DOUBLE)"})
		case "initialized":
		case "account/read":
			switch mode {
			case SignedOut:
				respond(m.ID, map[string]any{"account": nil, "requiresOpenaiAuth": true})
			case APIKey:
				respond(m.ID, map[string]any{"account": map[string]any{"type": "apiKey"}, "requiresOpenaiAuth": true})
			default:
				respond(m.ID, map[string]any{"account": map[string]any{"type": "chatgpt", "email": "owner@example.test", "planType": "plus"}, "requiresOpenaiAuth": true})
			}
		case "thread/start":
			if mode == SignedOut || mode == APIKey {
				// The planner must stop at account/read and never start a turn.
				fmt.Fprintln(os.Stderr, "fake: thread/start after a failed sign-in check")
				return 9
			}
			var p struct {
				Sandbox        string `json:"sandbox"`
				ApprovalPolicy string `json:"approvalPolicy"`
				Ephemeral      bool   `json:"ephemeral"`
				Cwd            string `json:"cwd"`
			}
			_ = json.Unmarshal(m.Params, &p)
			if p.Sandbox != "read-only" || p.ApprovalPolicy != "never" || !p.Ephemeral || p.Cwd == "" {
				rpcErr(m.ID, fmt.Sprintf("fake: unsafe thread settings %+v", p))
				continue
			}
			respond(m.ID, map[string]any{"thread": map[string]any{"id": threadID}})
		case "turn/start":
			var p struct {
				ThreadID     string          `json:"threadId"`
				OutputSchema json.RawMessage `json:"outputSchema"`
			}
			_ = json.Unmarshal(m.Params, &p)
			if p.ThreadID != threadID || len(p.OutputSchema) == 0 || string(p.OutputSchema) == "null" {
				rpcErr(m.ID, "fake: turn/start without thread or output schema")
				continue
			}
			respond(m.ID, map[string]any{"turn": map[string]any{"id": turnID, "status": "inProgress", "items": []any{}}})
			notify("turn/started", map[string]any{"threadId": threadID, "turn": map[string]any{"id": turnID, "status": "inProgress", "items": []any{}}})
			if code, done := playTurn(mode, threadID, turnID, notify, send); done {
				return code
			}
		default:
			if len(m.ID) > 0 && m.Method == "" {
				continue // client's answer to our server request
			}
			if len(m.ID) > 0 {
				rpcErr(m.ID, "fake: unknown method "+m.Method)
			}
		}
	}
	return 0
}

func playTurn(mode, threadID, turnID string, notify func(string, any), send func(any)) (int, bool) {
	item := func(it map[string]any) {
		notify("item/completed", map[string]any{"threadId": threadID, "turnId": turnID, "completedAtMs": time.Now().UnixMilli(), "item": it})
	}
	finish := func(status string) {
		notify("turn/completed", map[string]any{"threadId": threadID, "turn": map[string]any{"id": turnID, "status": status, "items": []any{}}})
	}
	answer := func(text string) {
		item(map[string]any{"type": "agentMessage", "id": "msg_1", "text": text})
		finish("completed")
	}
	switch mode {
	case OKDefine, SignedOut, APIKey:
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null},{"name":"body","type":"text","required":false,"default":null}]}`)
	case OKAdd:
		answer(`{"action":"add_fields","resource":"notes","fields":[{"name":"priority","type":"int","required":false,"default":"0"}]}`)
	case NotJSON:
		answer("Sure! I'd create a notes table with a title and a body.")
	case ExtraField:
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null}],"sql":"DROP TABLE app.notes"}`)
	case BadType:
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"varchar(10)","required":true,"default":null}]}`)
	case ToolUse:
		item(map[string]any{"type": "commandExecution", "id": "cmd_1", "command": "ls", "status": "completed"})
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null}]}`)
	case ServerRequest:
		send(map[string]any{"id": 900, "method": "item/commandExecution/requestApproval", "params": map[string]any{"threadId": threadID, "turnId": turnID, "itemId": "cmd_1", "command": "rm -rf /"}})
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null}]}`)
	case TurnFailed:
		finish("failed")
	case Hang:
		time.Sleep(time.Hour)
	case Crash:
		return 3, true
	}
	return 0, false
}
