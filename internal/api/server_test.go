package api

import (
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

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
		Command: []string{os.Args[0], "-test.run=^$"},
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
