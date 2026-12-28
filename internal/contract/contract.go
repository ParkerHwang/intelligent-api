// Package contract defines the interface format that the local Codex and the
// server agent agree on: one resource with typed fields, versioned over time.
//
// The Go server, not the AI, owns every rule in this package. A planner (mock
// or real) can only propose a contract; Validate and Diff decide what may run.
package contract

import (
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// FieldType is the small, closed set of types v1 supports.
type FieldType string

const (
	TypeString    FieldType = "string"
	TypeText      FieldType = "text"
	TypeInt       FieldType = "int"
	TypeBool      FieldType = "bool"
	TypeTimestamp FieldType = "timestamp"
)

var sqlTypes = map[FieldType]string{
	TypeString:    "varchar(255)",
	TypeText:      "text",
	TypeInt:       "bigint",
	TypeBool:      "boolean",
	TypeTimestamp: "timestamptz",
}

// Field is one column of a resource.
type Field struct {
	Name     string    `json:"name"`
	Type     FieldType `json:"type"`
	Required bool      `json:"required,omitempty"`
	// Default is a literal (as text) used for rows that existed before the
	// field was added, and for requests that leave the field out.
	Default *string `json:"default,omitempty"`
}

// Contract is one version of one resource's interface.
type Contract struct {
	Resource string  `json:"resource"`
	Version  int     `json:"version"`
	Fields   []Field `json:"fields"`
}

// Path is the only data-plane path this contract opens.
func (c Contract) Path() string { return "/api/" + c.Resource }

// Field returns a field by name.
func (c Contract) Field(name string) (Field, bool) {
	for _, f := range c.Fields {
		if f.Name == name {
			return f, true
		}
	}
	return Field{}, false
}

var ident = regexp.MustCompile(`^[a-z][a-z0-9_]{0,39}$`)

var reserved = map[string]bool{"id": true, "created_at": true}

// sqlReserved are PostgreSQL's reserved key words. Names are placed in SQL
// unquoted, so one of these as a resource or field name would make the DDL
// fail at apply time; refuse it at propose time instead.
var sqlReserved = map[string]bool{}

func init() {
	for _, w := range strings.Fields(`all analyse analyze and any array as asc asymmetric authorization binary both
		case cast check collate collation column concurrently constraint create cross current_catalog
		current_date current_role current_schema current_time current_timestamp current_user default
		deferrable desc distinct do else end except false fetch for foreign freeze from full grant group
		having ilike in initially inner intersect into is isnull join lateral leading left like limit
		localtime localtimestamp natural not notnull null offset on only or order outer overlaps placing
		primary references returning right select session_user similar some symmetric system_user table
		tablesample then to trailing true union unique user using variadic verbose when where window with`) {
		sqlReserved[w] = true
	}
}

// Validate checks names, types and defaults. It never trusts planner output.
func (c Contract) Validate() error {
	if !ident.MatchString(c.Resource) {
		return fmt.Errorf("resource name %q must match %s", c.Resource, ident)
	}
	if sqlReserved[c.Resource] {
		return fmt.Errorf("resource name %q is an SQL key word", c.Resource)
	}
	if len(c.Fields) == 0 {
		return fmt.Errorf("resource %q needs at least one field", c.Resource)
	}
	seen := map[string]bool{}
	for _, f := range c.Fields {
		if !ident.MatchString(f.Name) {
			return fmt.Errorf("field name %q must match %s", f.Name, ident)
		}
		if reserved[f.Name] {
			return fmt.Errorf("field name %q is reserved", f.Name)
		}
		if sqlReserved[f.Name] {
			return fmt.Errorf("field name %q is an SQL key word", f.Name)
		}
		if seen[f.Name] {
			return fmt.Errorf("field %q appears twice", f.Name)
		}
		seen[f.Name] = true
		if _, ok := sqlTypes[f.Type]; !ok {
			return fmt.Errorf("field %q has unsupported type %q", f.Name, f.Type)
		}
		if f.Default != nil {
			if _, err := f.SQLDefault(); err != nil {
				return err
			}
		}
	}
	return nil
}

// SQLType is the PostgreSQL column type.
func (f Field) SQLType() string { return sqlTypes[f.Type] }

// SQLDefault renders the default as a safe SQL literal (never raw input).
func (f Field) SQLDefault() (string, error) {
	if f.Default == nil {
		return "", nil
	}
	v := *f.Default
	switch f.Type {
	case TypeInt:
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			return "", fmt.Errorf("default for %q is not an int: %q", f.Name, v)
		}
		return strconv.FormatInt(n, 10), nil
	case TypeBool:
		b, err := strconv.ParseBool(v)
		if err != nil {
			return "", fmt.Errorf("default for %q is not a bool: %q", f.Name, v)
		}
		return strconv.FormatBool(b), nil
	case TypeString, TypeText:
		return quoteLiteral(v), nil
	case TypeTimestamp:
		if v == "now" {
			return "now()", nil
		}
		return "", fmt.Errorf("timestamp default for %q may only be \"now\"", f.Name)
	}
	return "", fmt.Errorf("no default rule for type %q", f.Type)
}

func quoteLiteral(s string) string {
	out := []byte{'\''}
	for i := 0; i < len(s); i++ {
		if s[i] == '\'' {
			out = append(out, '\'')
		}
		out = append(out, s[i])
	}
	return string(append(out, '\''))
}

// Change is the server's classification of new vs. old.
type Change struct {
	Kind    string   `json:"kind"` // "create", "extend", "noop", "breaking"
	Added   []Field  `json:"added,omitempty"`
	Reasons []string `json:"reasons,omitempty"`
}

// Diff classifies a proposed contract against the current one (nil = none).
// v1 policy from the planning doc: additive changes may run after one
// confirmation; renames, removals and type changes are breaking and blocked.
func Diff(old *Contract, proposed Contract) Change {
	if old == nil {
		return Change{Kind: "create", Added: proposed.Fields}
	}
	var ch Change
	for _, of := range old.Fields {
		nf, ok := proposed.Field(of.Name)
		switch {
		case !ok:
			ch.Reasons = append(ch.Reasons, fmt.Sprintf("field %q would be removed", of.Name))
		case nf.Type != of.Type:
			ch.Reasons = append(ch.Reasons, fmt.Sprintf("field %q would change type %s -> %s", of.Name, of.Type, nf.Type))
		case nf.Required && !of.Required:
			ch.Reasons = append(ch.Reasons, fmt.Sprintf("field %q would become required", of.Name))
		}
	}
	for _, nf := range proposed.Fields {
		if _, ok := old.Field(nf.Name); ok {
			continue
		}
		if nf.Required && nf.Default == nil {
			ch.Reasons = append(ch.Reasons, fmt.Sprintf("new field %q is required but has no default for existing rows", nf.Name))
			continue
		}
		ch.Added = append(ch.Added, nf)
	}
	sort.Strings(ch.Reasons)
	switch {
	case len(ch.Reasons) > 0:
		ch.Kind = "breaking"
	case len(ch.Added) == 0:
		ch.Kind = "noop"
	default:
		ch.Kind = "extend"
	}
	return ch
}

// Merge keeps the old field order and appends added fields.
func Merge(old Contract, added []Field) Contract {
	out := Contract{Resource: old.Resource, Version: old.Version + 1}
	out.Fields = append(append([]Field{}, old.Fields...), added...)
	return out
}

// CreateTableSQL is the full DDL for a contract version. Identifiers come only
// from validated names, so they are safe to place in the statement.
func CreateTableSQL(schema string, c Contract) (string, error) {
	if err := c.Validate(); err != nil {
		return "", err
	}
	s := fmt.Sprintf("CREATE TABLE %s.%s (id bigserial PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now()", schema, c.Resource)
	for _, f := range c.Fields {
		col, err := columnSQL(f)
		if err != nil {
			return "", err
		}
		s += ", " + col
	}
	return s + ")", nil
}

// AddColumnSQL is the DDL for one additive field.
func AddColumnSQL(schema, resource string, f Field) (string, error) {
	col, err := columnSQL(f)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("ALTER TABLE %s.%s ADD COLUMN %s", schema, resource, col), nil
}

func columnSQL(f Field) (string, error) {
	col := f.Name + " " + f.SQLType()
	if f.Default != nil {
		d, err := f.SQLDefault()
		if err != nil {
			return "", err
		}
		col += " DEFAULT " + d
	}
	if f.Required {
		col += " NOT NULL"
	}
	return col, nil
}
