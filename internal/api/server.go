// Package api serves two doors from one process:
//   - /v1/...  control plane: requests, proposals, restore (admin token)
//   - /api/... data plane: only paths that a live contract opens
package api

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strconv"

	"github.com/jackc/pgx/v5/pgconn"

	"github.com/ParkerHwang/intelligent-api/internal/contract"
	"github.com/ParkerHwang/intelligent-api/internal/engine"
)

var sha256Hex = regexp.MustCompile(`^[0-9a-f]{64}$`)

type Server struct {
	Engine     *engine.Engine
	AdminToken string
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, 200, map[string]any{"ok": true, "planner": s.Engine.Planner.Name()})
	})
	mux.Handle("POST /v1/requests", s.admin(s.postRequest))
	mux.Handle("POST /v1/proposals", s.admin(s.proposeFields))
	mux.Handle("GET /v1/proposals/{id}", s.admin(s.getProposal))
	mux.Handle("POST /v1/proposals/{id}/apply", s.admin(s.applyProposal))
	mux.Handle("GET /v1/contracts", s.admin(s.listContracts))
	mux.Handle("POST /v1/resources/{resource}/restore", s.admin(s.restore))
	mux.Handle("GET /v1/resources/{resource}/fingerprint", s.admin(s.fingerprint))
	mux.HandleFunc("GET /api/{resource}", s.list)
	mux.HandleFunc("POST /api/{resource}", s.insert)
	return mux
}

func (s *Server) admin(h http.HandlerFunc) http.Handler {
	want := []byte("Bearer " + s.AdminToken)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.AdminToken == "" || subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), want) != 1 {
			writeJSON(w, 401, map[string]string{"error": "admin token required"})
			return
		}
		h(w, r)
	})
}

func (s *Server) postRequest(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Request string `json:"request"`
	}
	if !readJSON(w, r, &in) {
		return
	}
	p, err := s.Engine.Propose(r.Context(), in.Request)
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 201, p)
}

// proposeFields takes the fields as JSON (no planner, no text parsing).
func (s *Server) proposeFields(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Resource string           `json:"resource"`
		Fields   []contract.Field `json:"fields"`
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&in); err != nil {
		writeJSON(w, 400, map[string]string{"error": "invalid JSON body: want {resource, fields}"})
		return
	}
	if err := dec.Decode(&struct{}{}); err != io.EOF { // exactly one JSON value, nothing after it
		writeJSON(w, 400, map[string]string{"error": "invalid JSON body: want {resource, fields}"})
		return
	}
	p, err := s.Engine.ProposeFields(r.Context(), in.Resource, in.Fields)
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 201, p)
}

func (s *Server) getProposal(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		writeErr(w, engine.ErrBadInput)
		return
	}
	p, err := s.Engine.ProposalByID(r.Context(), id)
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 200, p)
}

func (s *Server) applyProposal(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		writeErr(w, engine.ErrBadInput)
		return
	}
	// Optional body {"content_sha256": "..."}: apply only the content that was approved.
	// An empty body keeps the v0.1 behaviour (no check).
	var in struct {
		ContentSHA256 string `json:"content_sha256"`
	}
	if r.ContentLength != 0 {
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<16))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&in); err != nil && !errors.Is(err, io.EOF) {
			writeJSON(w, 400, map[string]string{"error": "invalid JSON body: " + err.Error()})
			return
		}
		if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
			writeJSON(w, 400, map[string]string{"error": "invalid JSON body: more than one value"})
			return
		}
		if in.ContentSHA256 != "" && !sha256Hex.MatchString(in.ContentSHA256) {
			writeJSON(w, 400, map[string]string{"error": "content_sha256 must be 64 lower-case hex digits"})
			return
		}
	}
	c, err := s.Engine.ApplyChecked(r.Context(), id, in.ContentSHA256)
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 200, map[string]any{"applied": true, "contract": c, "path": c.Path()})
}

func (s *Server) listContracts(w http.ResponseWriter, r *http.Request) {
	cs, err := s.Engine.Contracts(r.Context())
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 200, cs)
}

func (s *Server) restore(w http.ResponseWriter, r *http.Request) {
	var in struct {
		ToVersion    int    `json:"to_version"`
		ConfirmToken string `json:"confirm_token"`
	}
	if !readJSON(w, r, &in) {
		return
	}
	res, err := s.Engine.Restore(r.Context(), r.PathValue("resource"), in.ToVersion, in.ConfirmToken)
	var nc *engine.NeedsConfirmError
	if errors.As(err, &nc) {
		writeJSON(w, 409, map[string]any{"error": err.Error(), "check": nc.Check})
		return
	}
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 200, res)
}

func (s *Server) fingerprint(w http.ResponseWriter, r *http.Request) {
	v, err := strconv.Atoi(r.URL.Query().Get("version"))
	if err != nil {
		writeErr(w, engine.ErrBadInput)
		return
	}
	sum, n, err := s.Engine.Fingerprint(r.Context(), r.PathValue("resource"), v)
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 200, map[string]any{"resource": r.PathValue("resource"), "columns_of_version": v, "rows": n, "md5": sum})
}

func (s *Server) list(w http.ResponseWriter, r *http.Request) {
	rows, err := s.Engine.List(r.Context(), r.PathValue("resource"))
	if err != nil {
		writeErr(w, err)
		return
	}
	writeJSON(w, 200, rows)
}

func (s *Server) insert(w http.ResponseWriter, r *http.Request) {
	var body map[string]any
	if !readJSON(w, r, &body) {
		return
	}
	row, err := s.Engine.Insert(r.Context(), r.PathValue("resource"), body)
	if err != nil {
		writeErr(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(201)
	_, _ = w.Write(append(row, '\n'))
}

func readJSON(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
	if err := dec.Decode(v); err != nil {
		writeJSON(w, 400, map[string]string{"error": "invalid JSON body"})
		return false
	}
	return true
}

// dbUnreachable reports that PostgreSQL could not be connected to, or is shutting down or starting up.
func dbUnreachable(err error) bool {
	var ce *pgconn.ConnectError
	var pe *pgconn.PgError
	return errors.As(err, &ce) || errors.As(err, &pe) && (pe.Code == "57P01" || pe.Code == "57P02" || pe.Code == "57P03")
}

func writeErr(w http.ResponseWriter, err error) {
	if dbUnreachable(err) {
		// Fixed text: the driver's message names the database, its user and its address.
		writeJSON(w, 503, map[string]string{"code": "database_unavailable",
			"error": "the server cannot reach its PostgreSQL database"})
		return
	}
	code := 500
	switch {
	case errors.Is(err, engine.ErrNotFound):
		code = 404
	case errors.Is(err, engine.ErrBadInput):
		code = 400
	case errors.Is(err, engine.ErrPlannerUnavailable):
		code = 503
	case errors.Is(err, engine.ErrNotPending), errors.Is(err, engine.ErrStale), errors.Is(err, engine.ErrNeedsDataLoss),
		errors.Is(err, engine.ErrContentChanged):
		code = 409
	}
	msg := err.Error()
	if code == 503 {
		// Fixed text only: nothing from the app-server or the model.
		msg = engine.ErrPlannerUnavailable.Error()
		if errors.Is(err, engine.ErrPlannerNotSignedIn) {
			msg = engine.ErrPlannerNotSignedIn.Error()
		}
	}
	writeJSON(w, code, map[string]string{"error": msg})
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	enc := json.NewEncoder(w)
	enc.SetIndent("", "  ")
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
}
