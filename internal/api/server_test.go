package api

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/ParkerHwang/intelligent-api/internal/engine"
	"github.com/ParkerHwang/intelligent-api/internal/fakeappserver"
	"github.com/ParkerHwang/intelligent-api/internal/planner"
)

func TestControlPlaneNeedsAdminToken(t *testing.T) {
	h := (&Server{Engine: engine.New(nil, planner.MockPlanner{}), AdminToken: "secret"}).Handler()
	for _, auth := range []string{"", "Bearer wrong"} {
		req := httptest.NewRequest("POST", "/v1/requests", strings.NewReader(`{"request":"create x with a"}`))
		if auth != "" {
			req.Header.Set("Authorization", auth)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusUnauthorized {
			t.Errorf("auth %q: got %d", auth, rec.Code)
		}
	}
	// An empty configured token must never open the control plane.
	h = (&Server{Engine: engine.New(nil, planner.MockPlanner{}), AdminToken: ""}).Handler()
	req := httptest.NewRequest("GET", "/v1/contracts", nil)
	req.Header.Set("Authorization", "Bearer ")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Errorf("empty token: got %d", rec.Code)
	}
}

func TestMain(m *testing.M) {
	fakeappserver.MaybeRun() // this test binary doubles as the fake app-server
	os.Exit(m.Run())
}

// A signed-out app-server (TEST DOUBLE) gives 503 with the sign-in hint, and
// the engine never touches the database (it has none here).
func TestSignedOutPlannerIs503(t *testing.T) {
	p := &planner.AppServerPlanner{
		Command: []string{os.Args[0], "-test.run=^$", "--"},
		Env:     []string{fakeappserver.EnvMode + "=" + fakeappserver.SignedOut},
		Timeout: 3 * time.Second,
	}
	h := (&Server{Engine: engine.New(nil, p), AdminToken: "secret"}).Handler()
	req := httptest.NewRequest("POST", "/v1/requests", strings.NewReader(`{"request":"a notes api"}`))
	req.Header.Set("Authorization", "Bearer secret")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "codex login") {
		t.Fatalf("got %d %s", rec.Code, rec.Body.String())
	}
}

// Every other planner failure gives the same fixed 503 body: no app-server
// stderr, error message or model text, even when those carry a secret.
func TestPlannerFailureIsFixed503(t *testing.T) {
	want, _ := json.Marshal(map[string]string{"error": engine.ErrPlannerUnavailable.Error()})
	for _, mode := range []string{fakeappserver.Crash, fakeappserver.ErrorText, fakeappserver.NotJSON, fakeappserver.TurnFailed, fakeappserver.LeakMCP} {
		p := &planner.AppServerPlanner{
			Command: []string{os.Args[0], "-test.run=^$", "--"},
			Env:     []string{fakeappserver.EnvMode + "=" + mode},
			Timeout: 3 * time.Second,
		}
		h := (&Server{Engine: engine.New(nil, p), AdminToken: "secret"}).Handler()
		req := httptest.NewRequest("POST", "/v1/requests", strings.NewReader(`{"request":"a notes api"}`))
		req.Header.Set("Authorization", "Bearer secret")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		var got map[string]string
		if rec.Code != http.StatusServiceUnavailable || json.Unmarshal(rec.Body.Bytes(), &got) != nil {
			t.Fatalf("%s: got %d %s", mode, rec.Code, rec.Body.String())
		}
		if g, _ := json.Marshal(got); string(g) != string(want) || strings.Contains(rec.Body.String(), fakeappserver.SecretText) {
			t.Fatalf("%s: body %s, want exactly %s", mode, rec.Body.String(), want)
		}
	}
}

// The structured propose endpoint takes exactly {resource, fields}.
func TestProposeFieldsBodyIsStrict(t *testing.T) {
	h := (&Server{Engine: engine.New(nil, planner.MockPlanner{}), AdminToken: "secret"}).Handler()
	for _, body := range []string{`{"resource":"notes","fields":[],"sql":"x"}`, `not json`, `{"resource":"notes"} {}`,
		`{"resource":"notes"} x`, `{"resource":"notes"}]`,
		`{"resource":"notes","fields":[{"name":"a","type":"text","extra":1}]}`} {
		req := httptest.NewRequest("POST", "/v1/proposals", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer secret")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: got %d", body, rec.Code)
		}
	}
}

// The apply body is optional, but when sent it is {"content_sha256": <64 hex>} and nothing else.
func TestApplyBodyIsStrict(t *testing.T) {
	h := (&Server{Engine: engine.New(nil, planner.MockPlanner{}), AdminToken: "secret"}).Handler()
	for _, body := range []string{`{"content_sha256":"abc"}`, `{"content_sha256":"` + strings.Repeat("A", 64) + `"}`,
		`{"sha":"x"}`, `not json`, `{"content_sha256":""} {}`} {
		req := httptest.NewRequest("POST", "/v1/proposals/1/apply", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer secret")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: got %d", body, rec.Code)
		}
	}
}

// A stopped PostgreSQL gives a fixed 503 with a code, never the driver's text
// (which names the database, its user and its address).
func TestDatabaseUnreachableIsFixed503(t *testing.T) {
	pool, err := pgxpool.New(context.Background(), "postgres://secret_role@127.0.0.1:1/secret_db?connect_timeout=2")
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	h := (&Server{Engine: engine.New(pool, planner.MockPlanner{}), AdminToken: "secret"}).Handler()
	for _, c := range [][3]string{
		{"GET", "/v1/contracts", ""},
		{"POST", "/v1/proposals", `{"resource":"notes","fields":[{"name":"title","type":"string"}]}`},
		{"GET", "/api/notes", ""},
	} {
		req := httptest.NewRequest(c[0], c[1], strings.NewReader(c[2]))
		req.Header.Set("Authorization", "Bearer secret")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		body := rec.Body.String()
		if rec.Code != 503 || !strings.Contains(body, `"code": "database_unavailable"`) || strings.Contains(body, "secret_") {
			t.Errorf("%s %s: got %d %s", c[0], c[1], rec.Code, body)
		}
	}
	for code, want := range map[string]bool{"57P01": true, "57P03": true, "23505": false} {
		if got := dbUnreachable(fmt.Errorf("query: %w", &pgconn.PgError{Code: code})); got != want {
			t.Errorf("SQLSTATE %s: unreachable=%v, want %v", code, got, want)
		}
	}
}
