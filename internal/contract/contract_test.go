package contract

import (
	"strings"
	"testing"
)

func str(s string) *string { return &s }

func notes() Contract {
	return Contract{Resource: "notes", Version: 1, Fields: []Field{
		{Name: "title", Type: TypeString, Required: true}, {Name: "body", Type: TypeText}}}
}

func TestDiff(t *testing.T) {
	v1 := notes()
	cases := []struct {
		name string
		old  *Contract
		new  Contract
		kind string
	}{
		{"create", nil, v1, "create"},
		{"noop", &v1, v1, "noop"},
		{"additive optional", &v1, Contract{Resource: "notes", Fields: append(notes().Fields, Field{Name: "priority", Type: TypeInt, Default: str("0")})}, "extend"},
		{"required without default", &v1, Contract{Resource: "notes", Fields: append(notes().Fields, Field{Name: "due", Type: TypeTimestamp, Required: true})}, "breaking"},
		{"remove field", &v1, Contract{Resource: "notes", Fields: notes().Fields[:1]}, "breaking"},
		{"type change", &v1, Contract{Resource: "notes", Fields: []Field{{Name: "title", Type: TypeInt, Required: true}, {Name: "body", Type: TypeText}}}, "breaking"},
		{"optional becomes required", &v1, Contract{Resource: "notes", Fields: []Field{{Name: "title", Type: TypeString, Required: true}, {Name: "body", Type: TypeText, Required: true}}}, "breaking"},
	}
	for _, c := range cases {
		if got := Diff(c.old, c.new); got.Kind != c.kind {
			t.Errorf("%s: kind %s, want %s (%v)", c.name, got.Kind, c.kind, got.Reasons)
		}
	}
}

func TestValidateRejectsUnsafeNames(t *testing.T) {
	for _, bad := range []string{"notes; drop table x", "Notes", "1notes", "no-tes", ""} {
		c := Contract{Resource: bad, Fields: []Field{{Name: "a", Type: TypeString}}}
		if c.Validate() == nil {
			t.Errorf("resource %q accepted", bad)
		}
	}
	c := Contract{Resource: "notes", Fields: []Field{{Name: "id", Type: TypeString}}}
	if c.Validate() == nil {
		t.Error("reserved field id accepted")
	}
	c = Contract{Resource: "notes", Fields: []Field{{Name: "n", Type: TypeInt, Default: str("1; drop")}}}
	if c.Validate() == nil {
		t.Error("non-int default accepted")
	}
}

func TestDefaultsAreQuoted(t *testing.T) {
	f := Field{Name: "s", Type: TypeString, Default: str("it's'); drop table x;--")}
	d, err := f.SQLDefault()
	if err != nil {
		t.Fatal(err)
	}
	if d != `'it''s''); drop table x;--'` {
		t.Fatalf("got %s", d)
	}
	ddl, _ := CreateTableSQL("app", notes())
	if !strings.HasPrefix(ddl, "CREATE TABLE app.notes (id bigserial PRIMARY KEY") || !strings.Contains(ddl, "title varchar(255) NOT NULL") {
		t.Fatalf("ddl: %s", ddl)
	}
}

func TestSQLKeyWordsAreRefused(t *testing.T) {
	for _, c := range []Contract{
		{Resource: "order", Version: 1, Fields: []Field{{Name: "a", Type: TypeText}}},
		{Resource: "orders", Version: 1, Fields: []Field{{Name: "user", Type: TypeText}}},
		{Resource: "orders", Version: 1, Fields: []Field{{Name: "check", Type: TypeBool}}},
	} {
		if err := c.Validate(); err == nil {
			t.Errorf("%+v: want an error", c)
		}
	}
	ok := Contract{Resource: "orders", Version: 1, Fields: []Field{{Name: "order_no", Type: TypeText}, {Name: "users", Type: TypeInt}}}
	if err := ok.Validate(); err != nil {
		t.Fatal(err)
	}
}
