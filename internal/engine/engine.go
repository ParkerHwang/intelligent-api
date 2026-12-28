// Package engine is the part of the Go server that holds final authority:
// it stores contracts, checks proposals against the v1 policy, runs DB
// changes inside one transaction with a snapshot first, and restores.
package engine

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"regexp"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/ParkerHwang/intelligent-api/internal/contract"
	"github.com/ParkerHwang/intelligent-api/internal/planner"
)

const (
	dataSchema = "app"
	snapSchema = "iapi_snap"
	// lockClass is the first key of every resource lock (see lockResource).
	lockClass int32 = 7_200_115
)

var (
	ErrNotFound       = errors.New("not found")
	ErrNotPending     = errors.New("proposal is not pending")
	ErrStale          = errors.New("resource changed since this proposal was made; ask again")
	ErrContentChanged = errors.New("the proposal's content is not the one approved; nothing applied")
	ErrNeedsDataLoss  = errors.New("restore would lose data; confirm with the returned token")
	ErrBadInput       = errors.New("bad input")
	// ErrPlannerUnavailable is the only text a planner failure ever shows a
	// client: never the app-server's stderr, its error messages or the model's
	// answer.
	ErrPlannerUnavailable = errors.New("the planner gave no valid proposal; nothing was proposed or applied, so the same request can be sent again")
	// ErrPlannerNotSignedIn is the one planner failure the owner can fix
	// themselves. It also matches ErrPlannerUnavailable.
	ErrPlannerNotSignedIn error = notSignedIn{}
)

type notSignedIn struct{}

func (notSignedIn) Error() string {
	return "codex app-server is not signed in with ChatGPT on this computer: run `codex login` yourself and choose Sign in with ChatGPT; nothing was proposed or applied"
}
func (notSignedIn) Is(target error) bool { return target == ErrPlannerUnavailable }

var resourceName = regexp.MustCompile(`^[a-z][a-z0-9_]{0,39}$`)

// Engine is safe for concurrent use.
type Engine struct {
	DB      *pgxpool.Pool
	Planner planner.Planner
	// FailAfterDDL is a test hook: when set, it runs inside the change
	// transaction after the DDL and before commit. Returning an error must
	// leave the database exactly as it was.
	FailAfterDDL func(resource string) error
	// BeforeApplyTx is a test hook: it runs in Apply after the first read of the
	// proposal and before the transaction that locks it.
	BeforeApplyTx func(id int64)
}

func New(db *pgxpool.Pool, p planner.Planner) *Engine { return &Engine{DB: db, Planner: p} }

// Migrate creates the engine's own tables. It never touches data in "app".
func (e *Engine) Migrate(ctx context.Context) error {
	_, err := e.DB.Exec(ctx, `
CREATE SCHEMA IF NOT EXISTS iapi;
CREATE SCHEMA IF NOT EXISTS app;
CREATE SCHEMA IF NOT EXISTS iapi_snap;
CREATE TABLE IF NOT EXISTS iapi.contracts (
  resource text NOT NULL, version int NOT NULL, spec jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (resource, version));
CREATE TABLE IF NOT EXISTS iapi.current (resource text PRIMARY KEY, version int NOT NULL);
CREATE TABLE IF NOT EXISTS iapi.proposals (
  id bigserial PRIMARY KEY, request text NOT NULL, planner text NOT NULL,
  intent jsonb, kind text NOT NULL, resource text NOT NULL, from_version int,
  proposed jsonb, reasons jsonb, status text NOT NULL, error text,
  created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS iapi.changes (
  id bigserial PRIMARY KEY, resource text NOT NULL, kind text NOT NULL,
  from_version int, to_version int NOT NULL, snapshot text, proposal_id bigint,
  at timestamptz NOT NULL DEFAULT now());`)
	return err
}

// Proposal is what the server agent answers to a request.
type Proposal struct {
	ID             int64              `json:"id"`
	Request        string             `json:"request"`
	Planner        string             `json:"planner"`
	Resource       string             `json:"resource"`
	Kind           string             `json:"kind"`   // create | extend | breaking | noop
	Status         string             `json:"status"` // needs_confirmation | blocked | noop | applied | failed
	FromVersion    *int               `json:"from_version,omitempty"`
	ReusedExisting bool               `json:"reused_existing"`
	Added          []contract.Field   `json:"added,omitempty"`
	Reasons        []string           `json:"reasons,omitempty"`
	Proposed       *contract.Contract `json:"proposed,omitempty"`
	Message        string             `json:"message"`
	Error          string             `json:"error,omitempty"`
	// ContentSHA256 identifies exactly the proposed contract. An approver sends it back with
	// the apply, and Apply compares it inside the proposal's row lock.
	ContentSHA256 string `json:"content_sha256,omitempty"`
}

// ContentHash is the SHA-256 (hex) of a proposed contract's JSON encoding. It is computed
// by this server only, so clients never have to reproduce the encoding: they echo it.
func ContentHash(c *contract.Contract) string {
	if c == nil {
		return ""
	}
	b, _ := json.Marshal(c)
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// Current returns the live contract for a resource, or nil.
func (e *Engine) Current(ctx context.Context, q querier, resource string) (*contract.Contract, error) {
	var spec []byte
	err := q.QueryRow(ctx, `SELECT c.spec FROM iapi.current cur JOIN iapi.contracts c
		ON c.resource = cur.resource AND c.version = cur.version WHERE cur.resource = $1`, resource).Scan(&spec)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var c contract.Contract
	return &c, json.Unmarshal(spec, &c)
}

func (e *Engine) contractVersion(ctx context.Context, q querier, resource string, v int) (*contract.Contract, error) {
	var spec []byte
	err := q.QueryRow(ctx, `SELECT spec FROM iapi.contracts WHERE resource=$1 AND version=$2`, resource, v).Scan(&spec)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	var c contract.Contract
	return &c, json.Unmarshal(spec, &c)
}

// Contracts lists every live contract.
func (e *Engine) Contracts(ctx context.Context) ([]contract.Contract, error) {
	rows, err := e.DB.Query(ctx, `SELECT c.spec FROM iapi.current cur JOIN iapi.contracts c
		ON c.resource = cur.resource AND c.version = cur.version ORDER BY cur.resource`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []contract.Contract
	for rows.Next() {
		var spec []byte
		if err := rows.Scan(&spec); err != nil {
			return nil, err
		}
		var c contract.Contract
		if err := json.Unmarshal(spec, &c); err != nil {
			return nil, err
		}
		out = append(out, c)
	}
	return out, rows.Err()
}

// Propose asks the planner, then applies the server's own rules. Nothing in
// the database changes except one row in iapi.proposals.
func (e *Engine) Propose(ctx context.Context, request string) (*Proposal, error) {
	intent, err := e.Planner.Plan(ctx, request)
	if errors.Is(err, planner.ErrNotSignedIn) {
		return nil, ErrPlannerNotSignedIn // nothing stored
	}
	if errors.Is(err, planner.ErrPlanner) {
		// Only a fixed reason code reaches the local log; nothing stored.
		log.Printf("planner: no proposal (%s)", planner.ReasonOf(err))
		return nil, ErrPlannerUnavailable
	}
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrBadInput, err)
	}
	return e.proposeIntent(ctx, request, intent)
}

// StructuredPlanner names proposals made from structured fields, with no
// planner and no text parsing in between.
const StructuredPlanner = "structured (fields given as JSON; no planner)"

// ProposeFields proposes a resource definition from fields given directly,
// so nothing is lost by turning them into text and parsing it back. The same
// reuse rule, policy and validation as Propose apply.
func (e *Engine) ProposeFields(ctx context.Context, resource string, fields []contract.Field) (*Proposal, error) {
	if len(fields) == 0 || len(fields) > 40 {
		return nil, fmt.Errorf("%w: 1 to 40 fields", ErrBadInput)
	}
	seen := map[string]bool{}
	for _, f := range fields {
		if seen[f.Name] {
			return nil, fmt.Errorf("%w: field %q appears twice", ErrBadInput, f.Name)
		}
		seen[f.Name] = true
	}
	req, _ := json.Marshal(map[string]any{"resource": resource, "fields": fields})
	return e.proposeIntent(ctx, string(req), planner.Intent{Action: "define", Resource: resource, Fields: fields, Planner: StructuredPlanner})
}

func (e *Engine) proposeIntent(ctx context.Context, request string, intent planner.Intent) (*Proposal, error) {
	if !resourceName.MatchString(intent.Resource) {
		return nil, fmt.Errorf("%w: resource name %q", ErrBadInput, intent.Resource)
	}
	cur, err := e.Current(ctx, e.DB, intent.Resource)
	if err != nil {
		return nil, err
	}
	p := &Proposal{Request: request, Planner: intent.Planner, Resource: intent.Resource}

	var proposed contract.Contract
	switch {
	case cur == nil && intent.Action == "add_fields":
		return nil, fmt.Errorf("%w: %q does not exist yet; create it first", ErrBadInput, intent.Resource)
	case cur == nil:
		proposed = contract.Contract{Resource: intent.Resource, Version: 1, Fields: intent.Fields}
	default:
		// Reuse first: whatever the request says, an existing resource is
		// extended in place, never duplicated as a second endpoint.
		p.ReusedExisting = true
		v := cur.Version
		p.FromVersion = &v
		proposed = overlay(*cur, intent.Fields)
	}
	if err := proposed.Validate(); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrBadInput, err)
	}
	ch := contract.Diff(cur, proposed)
	p.Kind, p.Added, p.Reasons = ch.Kind, ch.Added, ch.Reasons
	switch ch.Kind {
	case "create":
		p.Status = "needs_confirmation"
		p.Proposed = &proposed
		p.Message = fmt.Sprintf("New resource %q with %d field(s) at %s. Apply to create it.", proposed.Resource, len(proposed.Fields), proposed.Path())
	case "extend":
		next := contract.Merge(*cur, ch.Added)
		p.Proposed = &next
		p.Status = "needs_confirmation"
		p.Message = fmt.Sprintf("%q already exists (v%d) at %s. Extend it to v%d by adding %s instead of making a new endpoint? Existing clients keep working.",
			cur.Resource, cur.Version, cur.Path(), next.Version, fieldNames(ch.Added))
	case "breaking":
		p.Status = "blocked"
		p.Message = "This change would break existing clients or data. v1 only applies additive changes; renames, removals and type changes need an explicit migration plan."
	case "noop":
		p.Status = "noop"
		p.Message = fmt.Sprintf("%q v%d already has everything asked for. Nothing to do.", cur.Resource, cur.Version)
	}

	intentJSON, _ := json.Marshal(intent)
	propJSON, _ := json.Marshal(p.Proposed)
	reasonsJSON, _ := json.Marshal(p.Reasons)
	err = e.DB.QueryRow(ctx, `INSERT INTO iapi.proposals
		(request, planner, intent, kind, resource, from_version, proposed, reasons, status)
		VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING id`,
		request, intent.Planner, intentJSON, p.Kind, p.Resource, p.FromVersion, propJSON, reasonsJSON, p.Status).Scan(&p.ID)
	p.ContentSHA256 = ContentHash(p.Proposed)
	return p, err
}

// StoredProposal is a proposal as the server recorded it, with its current status.
type StoredProposal struct {
	ID          int64              `json:"id"`
	Resource    string             `json:"resource"`
	Kind        string             `json:"kind"`
	Status      string             `json:"status"` // needs_confirmation | blocked | noop | applied | failed
	FromVersion *int               `json:"from_version,omitempty"`
	Proposed    *contract.Contract `json:"proposed,omitempty"`
	Reasons     []string           `json:"reasons,omitempty"`
	Error       string             `json:"error,omitempty"`
	// ContentSHA256: see Proposal.ContentSHA256.
	ContentSHA256 string `json:"content_sha256,omitempty"`
}

// ProposalByID reads one stored proposal, so a client that lost an apply
// response can see whether it was applied.
func (e *Engine) ProposalByID(ctx context.Context, id int64) (*StoredProposal, error) {
	var p StoredProposal
	var proposed, reasons []byte
	var errText *string
	err := e.DB.QueryRow(ctx, `SELECT id, resource, kind, status, from_version, proposed, reasons, error
		FROM iapi.proposals WHERE id=$1`, id).Scan(&p.ID, &p.Resource, &p.Kind, &p.Status, &p.FromVersion, &proposed, &reasons, &errText)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	if len(proposed) > 0 && string(proposed) != "null" {
		var c contract.Contract
		if err := json.Unmarshal(proposed, &c); err != nil {
			return nil, err
		}
		p.Proposed = &c
		p.ContentSHA256 = ContentHash(&c)
	}
	if len(reasons) > 0 {
		_ = json.Unmarshal(reasons, &p.Reasons)
	}
	if errText != nil {
		p.Error = *errText
	}
	return &p, nil
}

// overlay keeps current fields (taking a requested definition when the same
// name appears, so type changes are caught) and appends new ones.
func overlay(cur contract.Contract, req []contract.Field) contract.Contract {
	out := contract.Contract{Resource: cur.Resource, Version: cur.Version}
	for _, f := range cur.Fields {
		for _, r := range req {
			if r.Name == f.Name {
				f = r
				break
			}
		}
		out.Fields = append(out.Fields, f)
	}
	for _, r := range req {
		if _, ok := cur.Field(r.Name); !ok {
			out.Fields = append(out.Fields, r)
		}
	}
	return out
}

func fieldNames(fs []contract.Field) string {
	n := make([]string, len(fs))
	for i, f := range fs {
		n[i] = fmt.Sprintf("%s:%s", f.Name, f.Type)
	}
	return strings.Join(n, ", ")
}

// Apply runs a pending create/extend proposal. Snapshot, DDL, contract and
// bookkeeping all happen in one transaction: any failure rolls back all of it.
func (e *Engine) Apply(ctx context.Context, id int64) (*contract.Contract, error) {
	return e.ApplyChecked(ctx, id, "")
}

// ApplyChecked is Apply that, when wantSHA256 is set, applies only if the proposal's content
// still hashes to it. The comparison runs inside the transaction, after the proposal row is
// locked, on the content read under that lock, so nothing can change between the check and
// the apply.
func (e *Engine) ApplyChecked(ctx context.Context, id int64, wantSHA256 string) (*contract.Contract, error) {
	var kind, resource, status string
	var fromVersion *int
	var proposedJSON []byte
	err := e.DB.QueryRow(ctx, `SELECT kind, resource, from_version, proposed, status FROM iapi.proposals WHERE id=$1`, id).
		Scan(&kind, &resource, &fromVersion, &proposedJSON, &status)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	if status != "needs_confirmation" {
		return nil, fmt.Errorf("%w (status %s)", ErrNotPending, status)
	}
	var next contract.Contract
	if err := json.Unmarshal(proposedJSON, &next); err != nil {
		return nil, err
	}
	if err := next.Validate(); err != nil { // re-check: never trust stored planner output
		return nil, fmt.Errorf("%w: %v", ErrBadInput, err)
	}

	if e.BeforeApplyTx != nil {
		e.BeforeApplyTx(id)
	}
	applyErr := pgx.BeginFunc(ctx, e.DB, func(tx pgx.Tx) error {
		if err := lockResource(ctx, tx, resource, true); err != nil {
			return err
		}
		var st, lockedKind, lockedResource string
		var lockedJSON []byte
		if err := tx.QueryRow(ctx, `SELECT status, kind, resource, proposed FROM iapi.proposals WHERE id=$1 FOR UPDATE`, id).
			Scan(&st, &lockedKind, &lockedResource, &lockedJSON); err != nil {
			return err
		}
		if st != "needs_confirmation" {
			return fmt.Errorf("%w (status %s)", ErrNotPending, st)
		}
		if lockedKind != kind || lockedResource != resource {
			return ErrContentChanged // the resource lock taken above would be the wrong one
		}
		// Use the content as read under the lock, never the copy read before it.
		next = contract.Contract{}
		if err := json.Unmarshal(lockedJSON, &next); err != nil {
			return err
		}
		if err := next.Validate(); err != nil {
			return fmt.Errorf("%w: %v", ErrBadInput, err)
		}
		if wantSHA256 != "" && ContentHash(&next) != wantSHA256 {
			return ErrContentChanged
		}
		cur, err := e.Current(ctx, tx, resource)
		if err != nil {
			return err
		}
		if (cur == nil) != (fromVersion == nil) || (cur != nil && cur.Version != *fromVersion) {
			return ErrStale
		}
		var changeID int64
		if err := tx.QueryRow(ctx, `INSERT INTO iapi.changes (resource, kind, from_version, to_version, proposal_id)
			VALUES ($1,$2,$3,$4,$5) RETURNING id`, resource, kind, fromVersion, next.Version, id).Scan(&changeID); err != nil {
			return err
		}
		switch kind {
		case "create":
			ddl, err := contract.CreateTableSQL(dataSchema, next)
			if err != nil {
				return err
			}
			if _, err := tx.Exec(ctx, ddl); err != nil {
				return fmt.Errorf("create table: %w", err)
			}
		case "extend":
			snap, err := snapshot(ctx, tx, resource, cur.Version, changeID)
			if err != nil {
				return err
			}
			if _, err := tx.Exec(ctx, `UPDATE iapi.changes SET snapshot=$1 WHERE id=$2`, snap, changeID); err != nil {
				return err
			}
			for _, f := range next.Fields[len(cur.Fields):] {
				ddl, err := contract.AddColumnSQL(dataSchema, resource, f)
				if err != nil {
					return err
				}
				if _, err := tx.Exec(ctx, ddl); err != nil {
					return fmt.Errorf("add column %s: %w", f.Name, err)
				}
			}
		default:
			return fmt.Errorf("%w: cannot apply kind %s", ErrBadInput, kind)
		}
		if e.FailAfterDDL != nil {
			if err := e.FailAfterDDL(resource); err != nil {
				return err
			}
		}
		spec, _ := json.Marshal(next)
		if _, err := tx.Exec(ctx, `INSERT INTO iapi.contracts (resource, version, spec) VALUES ($1,$2,$3)`, resource, next.Version, spec); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `INSERT INTO iapi.current (resource, version) VALUES ($1,$2)
			ON CONFLICT (resource) DO UPDATE SET version = EXCLUDED.version`, resource, next.Version); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, `UPDATE iapi.proposals SET status='applied' WHERE id=$1`, id)
		return err
	})
	if errors.Is(applyErr, ErrContentChanged) {
		// Refused for this caller only: the proposal itself did not fail, it was not the one approved.
		return nil, applyErr
	}
	if applyErr != nil {
		// The transaction is gone; record the failure on its own.
		_, _ = e.DB.Exec(ctx, `UPDATE iapi.proposals SET status='failed', error=$2 WHERE id=$1 AND status='needs_confirmation'`, id, applyErr.Error())
		return nil, applyErr
	}
	return &next, nil
}

// snapshot copies the table as it is now. Names come from validated parts only.
func snapshot(ctx context.Context, tx pgx.Tx, resource string, version int, changeID int64) (string, error) {
	name := fmt.Sprintf("%s__v%d__c%d", resource, version, changeID)
	if _, err := tx.Exec(ctx, fmt.Sprintf(`CREATE TABLE %s.%s AS TABLE %s.%s`, snapSchema, name, dataSchema, resource)); err != nil {
		return "", fmt.Errorf("snapshot: %w", err)
	}
	return name, nil
}

// RestoreResult reports what a restore did.
type RestoreResult struct {
	Resource      string `json:"resource"`
	FromVersion   int    `json:"from_version"`
	ToVersion     int    `json:"to_version"`
	UsedSnapshot  string `json:"used_snapshot"`
	SavedSnapshot string `json:"saved_snapshot"`
	RowsRestored  int64  `json:"rows_restored"`
	RestoreCheck
}

// RestoreCheck is what a restore would lose, measured under the lock.
type RestoreCheck struct {
	// RowsLost: rows whose shared columns are not in the snapshot (added or
	// edited after it was taken).
	RowsLost int64 `json:"rows_lost"`
	// DroppedColumns exist now but not in the target version; their values
	// leave the live table (they stay in the saved snapshot).
	DroppedColumns []string `json:"dropped_columns"`
	// RowsWithDroppedValues: rows holding a non-null value in a dropped column.
	RowsWithDroppedValues int64 `json:"rows_with_dropped_values"`
	// ConfirmToken binds a confirmation to exactly this check: resource,
	// versions, snapshot, counts and a hash of every current row. Any write in
	// between changes it, so the caller must look again.
	ConfirmToken string `json:"confirm_token,omitempty"`
}

// NeedsConfirmError carries the check the caller has to confirm.
type NeedsConfirmError struct{ Check RestoreCheck }

func (e *NeedsConfirmError) Error() string {
	return fmt.Sprintf("%v: %d row(s) changed since the snapshot, %d row(s) with values in dropped column(s) %v",
		ErrNeedsDataLoss, e.Check.RowsLost, e.Check.RowsWithDroppedValues, e.Check.DroppedColumns)
}
func (e *NeedsConfirmError) Unwrap() error { return ErrNeedsDataLoss }

// Restore puts a resource back to an earlier version: schema from that
// version's contract, rows from the snapshot taken when it was left. The
// current state is snapshotted first, so a restore can itself be undone.
// If anything would be lost, it returns NeedsConfirmError with a token;
// only a call carrying that same token, computed again under the lock,
// goes ahead.
func (e *Engine) Restore(ctx context.Context, resource string, toVersion int, confirmToken string) (*RestoreResult, error) {
	if !resourceName.MatchString(resource) {
		return nil, fmt.Errorf("%w: resource name", ErrBadInput)
	}
	var res *RestoreResult
	err := pgx.BeginFunc(ctx, e.DB, func(tx pgx.Tx) error {
		if err := lockResource(ctx, tx, resource, true); err != nil {
			return err
		}
		cur, err := e.Current(ctx, tx, resource)
		if err != nil {
			return err
		}
		if cur == nil {
			return ErrNotFound
		}
		if cur.Version == toVersion {
			return fmt.Errorf("%w: %s is already at v%d", ErrBadInput, resource, toVersion)
		}
		target, err := e.contractVersion(ctx, tx, resource, toVersion)
		if err != nil {
			return err
		}
		var snap string
		err = tx.QueryRow(ctx, `SELECT snapshot FROM iapi.changes WHERE resource=$1 AND from_version=$2
			AND snapshot IS NOT NULL ORDER BY id DESC LIMIT 1`, resource, toVersion).Scan(&snap)
		if errors.Is(err, pgx.ErrNoRows) {
			return fmt.Errorf("%w: no snapshot of %s v%d", ErrNotFound, resource, toVersion)
		}
		if err != nil {
			return err
		}

		shared := sharedFields(*cur, *target)
		check := RestoreCheck{DroppedColumns: []string{}}
		for _, f := range cur.Fields {
			if !hasField(shared, f.Name) {
				check.DroppedColumns = append(check.DroppedColumns, f.Name)
			}
		}
		common := columnList(contract.Contract{Fields: shared})
		var restored int64
		q := fmt.Sprintf(`SELECT (SELECT count(*) FROM (SELECT %[1]s FROM %[2]s.%[3]s EXCEPT SELECT %[1]s FROM %[4]s.%[5]s) d),
			(SELECT count(*) FROM %[4]s.%[5]s)`, common, dataSchema, resource, snapSchema, snap)
		if err := tx.QueryRow(ctx, q).Scan(&check.RowsLost, &restored); err != nil {
			return err
		}
		if len(check.DroppedColumns) > 0 {
			conds := make([]string, len(check.DroppedColumns))
			for i, c := range check.DroppedColumns {
				conds[i] = c + " IS NOT NULL"
			}
			q := fmt.Sprintf(`SELECT count(*) FROM %s.%s WHERE %s`, dataSchema, resource, strings.Join(conds, " OR "))
			if err := tx.QueryRow(ctx, q).Scan(&check.RowsWithDroppedValues); err != nil {
				return err
			}
		}
		if check.RowsLost > 0 || check.RowsWithDroppedValues > 0 {
			var rowsHash string
			q := fmt.Sprintf(`SELECT md5(COALESCE(string_agg(row_to_json(t)::text, '|' ORDER BY id), '')) FROM %s.%s t`, dataSchema, resource)
			if err := tx.QueryRow(ctx, q).Scan(&rowsHash); err != nil {
				return err
			}
			sum := sha256.Sum256([]byte(fmt.Sprintf("%s|%d|%d|%s|%d|%v|%d|%s",
				resource, cur.Version, toVersion, snap, check.RowsLost, check.DroppedColumns, check.RowsWithDroppedValues, rowsHash)))
			want := hex.EncodeToString(sum[:16])
			if confirmToken != want {
				check.ConfirmToken = want
				return &NeedsConfirmError{Check: check}
			}
		}

		var changeID int64
		if err := tx.QueryRow(ctx, `INSERT INTO iapi.changes (resource, kind, from_version, to_version)
			VALUES ($1,'restore',$2,$3) RETURNING id`, resource, cur.Version, toVersion).Scan(&changeID); err != nil {
			return err
		}
		saved, err := snapshot(ctx, tx, resource, cur.Version, changeID)
		if err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE iapi.changes SET snapshot=$1 WHERE id=$2`, saved, changeID); err != nil {
			return err
		}
		ddl, err := contract.CreateTableSQL(dataSchema, *target)
		if err != nil {
			return err
		}
		cols := columnList(*target)
		stmts := []string{
			fmt.Sprintf(`DROP TABLE %s.%s`, dataSchema, resource),
			ddl,
			fmt.Sprintf(`INSERT INTO %[1]s.%[2]s (%[3]s) SELECT %[3]s FROM %[4]s.%[5]s`, dataSchema, resource, cols, snapSchema, snap),
			fmt.Sprintf(`SELECT setval(pg_get_serial_sequence('%[1]s.%[2]s','id'), COALESCE((SELECT max(id) FROM %[1]s.%[2]s), 1), (SELECT count(*) > 0 FROM %[1]s.%[2]s))`, dataSchema, resource),
		}
		for _, s := range stmts {
			if _, err := tx.Exec(ctx, s); err != nil {
				return fmt.Errorf("restore: %w", err)
			}
		}
		if _, err := tx.Exec(ctx, `UPDATE iapi.current SET version=$2 WHERE resource=$1`, resource, toVersion); err != nil {
			return err
		}
		check.ConfirmToken = ""
		res = &RestoreResult{Resource: resource, FromVersion: cur.Version, ToVersion: toVersion,
			UsedSnapshot: snap, SavedSnapshot: saved, RowsRestored: restored, RestoreCheck: check}
		return nil
	})
	return res, err
}

func hasField(fs []contract.Field, name string) bool {
	for _, f := range fs {
		if f.Name == name {
			return true
		}
	}
	return false
}

func sharedFields(a, b contract.Contract) []contract.Field {
	var out []contract.Field
	for _, f := range a.Fields {
		if g, ok := b.Field(f.Name); ok && g.Type == f.Type {
			out = append(out, f)
		}
	}
	return out
}

func columnList(c contract.Contract) string {
	cols := []string{"id", "created_at"}
	for _, f := range c.Fields {
		cols = append(cols, f.Name)
	}
	return strings.Join(cols, ", ")
}

// Fingerprint hashes the rows of a resource over one version's columns, so
// evidence can show "same data before and after" without printing it.
func (e *Engine) Fingerprint(ctx context.Context, resource string, version int) (string, int64, error) {
	var sum string
	var n int64
	err := pgx.BeginFunc(ctx, e.DB, func(tx pgx.Tx) error {
		if err := lockResource(ctx, tx, resource, false); err != nil {
			return err
		}
		c, err := e.contractVersion(ctx, tx, resource, version)
		if err != nil {
			return err
		}
		q := fmt.Sprintf(`SELECT md5(COALESCE(string_agg(row_to_json(t)::text, '|' ORDER BY id), '')), count(*)
			FROM (SELECT %s FROM %s.%s) t`, columnList(*c), dataSchema, resource)
		return tx.QueryRow(ctx, q).Scan(&sum, &n)
	})
	return sum, n, err
}

// ---------------- data plane ----------------

// List returns rows as JSON objects, under the shared resource lock.
func (e *Engine) List(ctx context.Context, resource string) ([]json.RawMessage, error) {
	if !resourceName.MatchString(resource) {
		return nil, ErrNotFound
	}
	out := []json.RawMessage{}
	err := pgx.BeginFunc(ctx, e.DB, func(tx pgx.Tx) error {
		if err := lockResource(ctx, tx, resource, false); err != nil {
			return err
		}
		c, err := e.Current(ctx, tx, resource)
		if err != nil {
			return err
		}
		if c == nil {
			return ErrNotFound
		}
		rows, err := tx.Query(ctx, fmt.Sprintf(`SELECT row_to_json(t) FROM %s.%s t ORDER BY id`, dataSchema, c.Resource))
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var b []byte
			if err := rows.Scan(&b); err != nil {
				return err
			}
			out = append(out, json.RawMessage(b))
		}
		return rows.Err()
	})
	return out, err
}

// Insert validates a body against the live contract and stores it.
// The contract is read under the shared resource lock, in the same
// transaction as the write, so a write never lands mid schema change.
func (e *Engine) Insert(ctx context.Context, resource string, body map[string]any) (json.RawMessage, error) {
	if !resourceName.MatchString(resource) {
		return nil, ErrNotFound
	}
	var out json.RawMessage
	err := pgx.BeginFunc(ctx, e.DB, func(tx pgx.Tx) error {
		if err := lockResource(ctx, tx, resource, false); err != nil {
			return err
		}
		c, err := e.Current(ctx, tx, resource)
		if err != nil {
			return err
		}
		if c == nil {
			return ErrNotFound
		}
		out, err = insertRow(ctx, tx, *c, body)
		return err
	})
	return out, err
}

func insertRow(ctx context.Context, tx pgx.Tx, c contract.Contract, body map[string]any) (json.RawMessage, error) {
	for k := range body {
		if _, ok := c.Field(k); !ok {
			return nil, fmt.Errorf("%w: field %q is not in %s v%d", ErrBadInput, k, c.Resource, c.Version)
		}
	}
	var cols, ph []string
	var args []any
	for _, f := range c.Fields {
		v, ok := body[f.Name]
		if !ok || v == nil {
			if f.Required && f.Default == nil {
				return nil, fmt.Errorf("%w: field %q is required", ErrBadInput, f.Name)
			}
			continue
		}
		val, err := coerce(f, v)
		if err != nil {
			return nil, err
		}
		cols = append(cols, f.Name)
		args = append(args, val)
		ph = append(ph, fmt.Sprintf("$%d", len(args)))
	}
	var q string
	if len(cols) == 0 {
		q = fmt.Sprintf(`WITH ins AS (INSERT INTO %s.%s DEFAULT VALUES RETURNING *) SELECT row_to_json(ins) FROM ins`, dataSchema, c.Resource)
	} else {
		q = fmt.Sprintf(`WITH ins AS (INSERT INTO %s.%s (%s) VALUES (%s) RETURNING *) SELECT row_to_json(ins) FROM ins`,
			dataSchema, c.Resource, strings.Join(cols, ", "), strings.Join(ph, ", "))
	}
	var b []byte
	if err := tx.QueryRow(ctx, q, args...).Scan(&b); err != nil {
		return nil, err
	}
	return b, nil
}

func coerce(f contract.Field, v any) (any, error) {
	bad := fmt.Errorf("%w: field %q must be %s", ErrBadInput, f.Name, f.Type)
	switch f.Type {
	case contract.TypeString, contract.TypeText:
		s, ok := v.(string)
		if !ok {
			return nil, bad
		}
		if f.Type == contract.TypeString && len(s) > 255 {
			return nil, fmt.Errorf("%w: field %q is longer than 255", ErrBadInput, f.Name)
		}
		return s, nil
	case contract.TypeInt:
		n, ok := v.(float64)
		if !ok || n != float64(int64(n)) {
			return nil, bad
		}
		return int64(n), nil
	case contract.TypeBool:
		b, ok := v.(bool)
		if !ok {
			return nil, bad
		}
		return b, nil
	case contract.TypeTimestamp:
		s, ok := v.(string)
		if !ok {
			return nil, bad
		}
		t, err := time.Parse(time.RFC3339, s)
		if err != nil {
			return nil, bad
		}
		return t, nil
	}
	return nil, bad
}

// Lock rule. Every transaction that reads a resource's contract and then
// touches its table takes that resource's lock first, and reads the contract
// only after holding it. Schema changes (Apply, Restore) hold it exclusive;
// data reads and writes hold it shared, so they run side by side but never
// in the middle of a schema change.
func lockResource(ctx context.Context, tx pgx.Tx, resource string, exclusive bool) error {
	fn := "pg_advisory_xact_lock_shared"
	if exclusive {
		fn = "pg_advisory_xact_lock"
	}
	_, err := tx.Exec(ctx, "SELECT "+fn+"($1, hashtext($2))", lockClass, resource)
	return err
}

type querier interface {
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}
