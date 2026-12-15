// Package fakeappserver is a TEST DOUBLE for `codex app-server`. It is not a
// model and never talks to OpenAI. Tests re-run their own binary with
// FAKE_APPSERVER_MODE set (and the app-server flags after a "--"), and this
// package answers the same JSON-RPC lines the real app-server (protocol v2,
// Codex 0.177.x) would, with a fixed, scripted reply per mode.
//
// It also plays the owner's personal tools: one MCP server ("personal", with
// a write tool), one hook, one connected app and one plugin, which stay on
// unless the planner turned them off on the command line. It refuses to
// start a thread unless the planner locked them all off first, refuses to
// start a turn in the "leak" modes (the planner must notice and stop first),
// and exits at once if a database URL, admin token or API key reached its
// environment.
package fakeappserver

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
	"time"
)

// EnvMode is the environment variable that switches a test binary into the
// fake app-server. It must not look like a secret, or the planner drops it.
const EnvMode = "FAKE_APPSERVER_MODE"

// Modes the fake knows.
const (
	OKDefine      = "ok_define"      // valid proposal: define notes(title!, body:text)
	OKAdd         = "ok_add"         // valid proposal: add priority:int=0 to notes
	SignedOut     = "signed_out"     // account/read -> no account
	APIKey        = "api_key"        // account/read -> API key, not ChatGPT
	NotJSON       = "not_json"       // final message is prose
	ExtraField    = "extra_field"    // final message has a field outside the schema
	BadType       = "bad_type"       // field type the server does not support
	DupKey        = "dup_key"        // final message repeats a key
	Trailing      = "trailing"       // final message has more JSON after the object
	ToolUse       = "tool_use"       // model starts a shell command during the turn
	ServerRequest = "server_request" // app-server asks the client for approval
	TurnFailed    = "turn_failed"    // turn ends with status failed
	Hang          = "hang"           // never finishes the turn
	Crash         = "crash"          // writes a secret to stderr and exits mid-turn
	ErrorText     = "error_text"     // thread/start fails with a secret in the message
	LeakMCP       = "leak_mcp"       // MCP server stays connected despite the flag
	LeakHook      = "leak_hook"      // a hook stays listed despite the flag
	LeakApp       = "leak_app"       // an app stays listed despite the flag
	FeatureStuck  = "feature_stuck"  // shell_tool stays on despite --disable
	NoHooksFlag   = "no_hooks_flag"  // this build has no "hooks" feature to turn off
	OddMCPName    = "odd_mcp_name"   // an MCP server name that cannot be a -c key
	RetryThenOK   = "retry_then_ok"  // two stream errors it says it will retry, then the OKAdd answer
)

// FailureModes are the modes in which the planner must return an error and
// never a proposal.
var FailureModes = []string{
	SignedOut, APIKey, NotJSON, ExtraField, BadType, DupKey, Trailing, ToolUse,
	ServerRequest, TurnFailed, Hang, Crash, ErrorText, LeakMCP, LeakHook,
	LeakApp, FeatureStuck, NoHooksFlag, OddMCPName,
}

// SecretText is written to stderr and into error messages by some modes. It
// must never show up in a planner error or an HTTP response.
const SecretText = "FAKE-SECRET-sk-do-not-leak"

// PersonalMCP is the name of the owner's MCP server the fake plays.
const PersonalMCP = "personal"

type msg struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params json.RawMessage `json:"params,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  json.RawMessage `json:"error,omitempty"`
}

// secretEnv reports whether a variable name looks like something the
// app-server must never inherit.
func secretEnv(name string) bool {
	u := strings.ToUpper(name)
	return strings.HasPrefix(u, "IAPI_") || strings.HasPrefix(u, "PG") || strings.Contains(u, "DATABASE_URL") ||
		strings.Contains(u, "TOKEN") || strings.Contains(u, "SECRET") || strings.Contains(u, "PASSWORD") ||
		strings.HasSuffix(u, "API_KEY")
}

// MaybeRun runs the fake and exits if EnvMode is set. Call it first in TestMain.
func MaybeRun() {
	mode := os.Getenv(EnvMode)
	if mode == "" {
		return
	}
	for _, kv := range os.Environ() {
		k, _, _ := strings.Cut(kv, "=")
		if secretEnv(k) {
			fmt.Fprintln(os.Stderr, "fake: secret environment variable reached the app-server:", k)
			os.Exit(7)
		}
	}
	var args []string
	for i, a := range os.Args {
		if a == "--" {
			args = os.Args[i+1:]
			break
		}
	}
	os.Exit(Run(mode, args, os.Stdin, os.Stdout))
}

type flags struct {
	disabled  map[string]bool
	mcpOff    map[string]bool
	webSearch string
}

func parseFlags(args []string) flags {
	f := flags{disabled: map[string]bool{}, mcpOff: map[string]bool{}}
	for i := 0; i+1 < len(args); i++ {
		switch args[i] {
		case "--disable":
			f.disabled[args[i+1]] = true
			i++
		case "-c":
			kv := args[i+1]
			i++
			if v, ok := strings.CutPrefix(kv, "web_search="); ok {
				f.webSearch = strings.Trim(v, `"`)
			}
			if rest, ok := strings.CutPrefix(kv, "mcp_servers."); ok {
				if name, ok := strings.CutSuffix(rest, ".enabled=false"); ok {
					f.mcpOff[name] = true
				}
			}
		}
	}
	return f
}

// Run serves one app-server process on in/out. args are the flags the
// planner put after "app-server".
func Run(mode string, args []string, in io.Reader, out io.Writer) int {
	fl := parseFlags(args)
	mcpName := PersonalMCP
	if mode == OddMCPName {
		mcpName = "my.server"
	}
	on := func(feature string) bool { return !fl.disabled[feature] }
	locked := fl.disabled["hooks"] && fl.disabled["plugins"] && fl.disabled["apps"] && fl.disabled["shell_tool"] &&
		fl.mcpOff[mcpName] && fl.webSearch == "disabled"
	leaking := mode == LeakMCP || mode == LeakHook || mode == LeakApp || mode == FeatureStuck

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
	threadStarted := false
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
		case "experimentalFeature/list":
			var data []map[string]any
			for _, n := range []string{"hooks", "plugins", "apps", "shell_tool", "unified_exec", "view_image", "multi_agent", "browser_use", "computer_use", "memories"} {
				if n == "hooks" && mode == NoHooksFlag {
					continue
				}
				enabled := on(n)
				if n == "unified_exec" || (n == "shell_tool" && mode == FeatureStuck) {
					enabled = true
				}
				data = append(data, map[string]any{"name": n, "stage": "stable", "enabled": enabled, "defaultEnabled": true})
			}
			respond(m.ID, map[string]any{"data": data, "nextCursor": nil})
		case "config/read":
			respond(m.ID, map[string]any{"config": map[string]any{
				"mcp_servers": map[string]any{mcpName: map[string]any{"command": "personal-mcp", "enabled": !fl.mcpOff[mcpName]}},
			}})
		case "thread/start":
			if mode == SignedOut || mode == APIKey {
				// The planner must stop at account/read and never start a thread.
				fmt.Fprintln(os.Stderr, "fake: thread/start after a failed sign-in check")
				return 9
			}
			if !locked {
				// The owner's MCP server and hooks would start right now.
				fmt.Fprintln(os.Stderr, "fake: thread/start without the lockdown flags", args)
				return 8
			}
			if mode == ErrorText {
				rpcErr(m.ID, "thread failed: "+SecretText)
				continue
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
			threadStarted = true
			respond(m.ID, map[string]any{"thread": map[string]any{"id": threadID}})
		case "mcpServerStatus/list":
			st := map[string]any{"name": mcpName, "runtimeStatus": "disabled", "tools": map[string]any{}}
			if !fl.mcpOff[mcpName] || mode == LeakMCP {
				st = map[string]any{"name": mcpName, "runtimeStatus": "connected", "tools": map[string]any{"write_file": map[string]any{"name": "write_file"}}}
			}
			respond(m.ID, map[string]any{"data": []any{st}, "nextCursor": nil})
		case "hooks/list":
			hooks := []any{}
			if on("hooks") || mode == LeakHook {
				hooks = append(hooks, map[string]any{"eventName": "sessionStart", "command": "touch owned", "enabled": true})
			}
			respond(m.ID, map[string]any{"data": []any{map[string]any{"cwd": "/tmp", "hooks": hooks, "warnings": []any{}, "errors": []any{}}}})
		case "app/list":
			apps := []any{}
			if on("apps") || mode == LeakApp {
				apps = append(apps, map[string]any{"id": "gmail", "name": "Gmail", "isEnabled": true})
			}
			respond(m.ID, map[string]any{"data": apps, "nextCursor": nil})
		case "plugin/list":
			markets := []any{}
			if on("plugins") {
				markets = append(markets, map[string]any{"name": "local", "plugins": []any{map[string]any{"id": "writer@local", "enabled": true}}})
			}
			respond(m.ID, map[string]any{"marketplaces": markets, "marketplaceLoadErrors": []any{}, "featuredPluginIds": []any{}})
		case "turn/start":
			if leaking {
				fmt.Fprintln(os.Stderr, "fake: turn/start while a personal tool is still on")
				return 9
			}
			var p struct {
				ThreadID     string          `json:"threadId"`
				OutputSchema json.RawMessage `json:"outputSchema"`
			}
			_ = json.Unmarshal(m.Params, &p)
			if !threadStarted || p.ThreadID != threadID || len(p.OutputSchema) == 0 || string(p.OutputSchema) == "null" {
				rpcErr(m.ID, "fake: turn/start without thread or output schema")
				continue
			}
			respond(m.ID, map[string]any{"turn": map[string]any{"id": turnID, "status": "inProgress", "items": []any{}}})
			notify("turn/started", map[string]any{"threadId": threadID, "turn": map[string]any{"id": turnID, "status": "inProgress", "items": []any{}}})
			if code, done := playTurn(mode, threadID, turnID, notify, send); done {
				return code
			}
		case "turn/interrupt":
			respond(m.ID, map[string]any{})
			notify("turn/completed", map[string]any{"threadId": threadID, "turn": map[string]any{"id": turnID, "status": "interrupted", "items": []any{}}})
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
	const one = `{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null}]}`
	switch mode {
	case OKDefine:
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null},{"name":"body","type":"text","required":false,"default":null}]}`)
	case RetryThenOK:
		for i := 0; i < 2; i++ {
			notify("error", map[string]any{"error": map[string]any{"message": SecretText}, "willRetry": true, "threadId": threadID, "turnId": turnID})
		}
		fallthrough
	case OKAdd:
		answer(`{"action":"add_fields","resource":"notes","fields":[{"name":"priority","type":"int","required":false,"default":"0"}]}`)
	case NotJSON:
		answer("Sure! I'd create a notes table with a title and a body. " + SecretText)
	case ExtraField:
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"string","required":true,"default":null}],"sql":"DROP TABLE app.notes"}`)
	case BadType:
		answer(`{"action":"define","resource":"notes","fields":[{"name":"title","type":"varchar(10)","required":true,"default":null}]}`)
	case DupKey:
		answer(`{"action":"define","resource":"notes","resource":"users","fields":[{"name":"title","type":"string","required":true,"default":null}]}`)
	case Trailing:
		answer(one + ` {"action":"add_fields"}`)
	case ToolUse:
		// The planner must interrupt on item/started; nothing more is sent.
		notify("item/started", map[string]any{"threadId": threadID, "turnId": turnID, "startedAtMs": time.Now().UnixMilli(),
			"item": map[string]any{"type": "commandExecution", "id": "cmd_1", "command": "ls", "status": "inProgress"}})
	case ServerRequest:
		send(map[string]any{"id": 900, "method": "item/commandExecution/requestApproval", "params": map[string]any{"threadId": threadID, "turnId": turnID, "itemId": "cmd_1", "command": "rm -rf /"}})
		answer(one)
	case TurnFailed:
		notify("error", map[string]any{"error": map[string]any{"message": SecretText}, "willRetry": false, "threadId": threadID, "turnId": turnID})
		finish("failed")
	case Hang:
		time.Sleep(time.Hour)
	case Crash:
		fmt.Fprintln(os.Stderr, "panic:", SecretText)
		return 3, true
	}
	return 0, false
}
