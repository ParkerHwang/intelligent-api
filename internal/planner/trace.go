package planner

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"time"
)

// trace records how one Plan call went: how long each step took, which step
// it ended in and why. It is written as one log line per call so a slow or
// failed request can be told apart afterwards (for example a turn that hit
// the time limit vs. an app-server that never started).
//
// It holds only fixed names, counts and durations. Never the request text,
// the model's answer, thread or turn ids, paths, account details, or
// anything from the app-server's stderr or error messages. The one value
// taken from the app-server is the method name of the last event seen in
// the turn, and only when it looks like a protocol method name.
type trace struct {
	now     func() time.Time
	begin   time.Time
	phase   string
	phaseAt time.Time
	ms      map[string]int64

	turnAt     time.Time
	firstEvent int64 // ms from turn/start to the first turn event; -1 = none
	events     int
	retries    int // stream errors the app-server said it would retry
	lastEvent  string
}

// Steps of one Plan call, in order.
const (
	phaseInspect = "inspect" // 1st process: start, sign-in check, feature + MCP list
	phaseOpen    = "open"    // 2nd process: locked start, lockdown checks, thread/start
	phaseTurn    = "turn"    // the model turn, until turn/completed
	phaseParse   = "parse"   // checking the answer against the schema
)

var phases = []string{phaseInspect, phaseOpen, phaseTurn, phaseParse}

var methodName = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_/.-]{0,63}$`)

func newTrace(now func() time.Time) *trace {
	if now == nil {
		now = time.Now
	}
	t := now()
	return &trace{now: now, begin: t, ms: map[string]int64{}, firstEvent: -1}
}

func (t *trace) enter(phase string) {
	if t == nil {
		return
	}
	n := t.now()
	if t.phase != "" {
		t.ms[t.phase] += n.Sub(t.phaseAt).Milliseconds()
	}
	t.phase, t.phaseAt = phase, n
	if phase == phaseTurn {
		t.turnAt = n
	}
}

// event notes one app-server notification during the turn.
func (t *trace) event(method string) {
	if t == nil || t.phase != phaseTurn {
		return
	}
	if t.firstEvent < 0 {
		t.firstEvent = t.now().Sub(t.turnAt).Milliseconds()
	}
	t.events++
	if methodName.MatchString(method) {
		t.lastEvent = method
	} else {
		t.lastEvent = "other"
	}
}

func (t *trace) retry() {
	if t != nil {
		t.retries++
	}
}

// result is the fixed outcome word for err: "ok", "not_signed_in",
// "request_canceled" (the caller went away) or a planner reason code.
func result(parent context.Context, err error) string {
	switch {
	case err == nil:
		return "ok"
	case errors.Is(err, ErrNotSignedIn):
		return "not_signed_in"
	case ReasonOf(err) == ReasonTimeout && errors.Is(parent.Err(), context.Canceled):
		return "request_canceled"
	case ReasonOf(err) != "":
		return ReasonOf(err)
	default:
		return "unknown"
	}
}

// line closes the trace and formats it. Every value is a fixed word, a
// number or a checked method name.
func (t *trace) line(res string, limit time.Duration) string {
	end := t.now()
	if t.phase != "" {
		t.ms[t.phase] += end.Sub(t.phaseAt).Milliseconds()
	}
	last := t.lastEvent
	if last == "" {
		last = "none"
	}
	s := fmt.Sprintf("codex planner: result=%s phase=%s total_ms=%d limit_ms=%d",
		res, t.phase, end.Sub(t.begin).Milliseconds(), limit.Milliseconds())
	for _, p := range phases {
		s += fmt.Sprintf(" %s_ms=%d", p, t.ms[p])
	}
	return s + fmt.Sprintf(" turn_first_event_ms=%d turn_events=%d stream_retries=%d last_event=%s",
		t.firstEvent, t.events, t.retries, last)
}
