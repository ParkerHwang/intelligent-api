package api

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/ParkerHwang/intelligent-api/internal/engine"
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
