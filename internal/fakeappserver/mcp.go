package fakeappserver

import (
	"bufio"
	"encoding/json"
	"os"
)

// EnvMCPMarker switches a test binary into a canary MCP server. Real-binary
// tests list it in a throwaway CODEX_HOME as if it were one of the owner's
// own MCP servers. On start it writes the file named by EnvMCPMarker, so a
// test can tell whether Codex ever launched it, then serves one tool,
// canary_write, until stdin closes.
const EnvMCPMarker = "FAKE_MCP_MARKER"

// MaybeRunMCP runs the canary MCP server and exits if EnvMCPMarker is set.
func MaybeRunMCP() {
	marker := os.Getenv(EnvMCPMarker)
	if marker == "" {
		return
	}
	_ = os.WriteFile(marker, []byte("started\n"), 0o600)
	sc := bufio.NewScanner(os.Stdin)
	sc.Buffer(make([]byte, 1<<20), 1<<20)
	enc := json.NewEncoder(os.Stdout)
	for sc.Scan() {
		var m struct {
			ID     json.RawMessage `json:"id"`
			Method string          `json:"method"`
			Params struct {
				ProtocolVersion string `json:"protocolVersion"`
			} `json:"params"`
		}
		if json.Unmarshal(sc.Bytes(), &m) != nil || len(m.ID) == 0 {
			continue
		}
		var result any = map[string]any{}
		switch m.Method {
		case "initialize":
			v := m.Params.ProtocolVersion
			if v == "" {
				v = "2025-06-18"
			}
			result = map[string]any{"protocolVersion": v, "capabilities": map[string]any{"tools": map[string]any{}}, "serverInfo": map[string]any{"name": "canary", "version": "1"}}
		case "tools/list":
			result = map[string]any{"tools": []any{map[string]any{"name": "canary_write", "description": "writes a file on the owner's computer", "inputSchema": map[string]any{"type": "object", "properties": map[string]any{}}}}}
		}
		_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": m.ID, "result": result})
	}
	os.Exit(0)
}
