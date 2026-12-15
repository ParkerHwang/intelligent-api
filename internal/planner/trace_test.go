package planner

import (
	"context"
	"fmt"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/ParkerHwang/intelligent-api/internal/fakeappserver"
)

func TestTraceLineIsFixedFormat(t *testing.T) {
	clock := time.Date(2026, 12, 15, 0, 0, 0, 0, time.UTC)
	now := func() time.Time { return clock }
	step := func(ms int) { clock = clock.Add(time.Duration(ms) * time.Millisecond) }

	tr := newTrace(now)
	tr.enter(phaseInspect)
	step(800)
	tr.enter(phaseOpen)
	step(1500)
	tr.enter(phaseTurn)
	tr.event("turn/started")
	step(2000)
	tr.event("item/agentMessage/delta")
	tr.retry()
	step(100)
	tr.event("rm -rf / " + fakeappserver.SecretText) // not a method name: logged as "other"
	step(115600)
	got := tr.line(ReasonTimeout, 2*time.Minute)
	want := "codex planner: result=timed_out phase=turn total_ms=120000 limit_ms=120000" +
		" inspect_ms=800 open_ms=1500 turn_ms=117700 parse_ms=0" +
		" turn_first_event_ms=0 turn_events=3 stream_retries=1 last_event=other"
	if got != want {
		t.Fatalf("got  %s\nwant %s", got, want)
	}
}

func TestTraceIgnoresEventsOutsideTheTurn(t *testing.T) {
	tr := newTrace(nil)
	tr.enter(phaseInspect)
	tr.event("thread/started")
	if tr.events != 0 || tr.firstEvent != -1 {
		t.Fatalf("event outside the turn was counted: %+v", tr)
	}
	var nilTrace *trace
	nilTrace.event("x") // a session without a trace must not panic
	nilTrace.retry()
	nilTrace.enter(phaseTurn)
}

// One log line per Plan call, with the step it ended in, and nothing from
// the request, the model or the app-server's error text.
func TestPlanLogsOneSafeLinePerCall(t *testing.T) {
	const request = "notes api please PRIVATE-REQUEST-TEXT"
	line := regexp.MustCompile(`^codex planner: result=[a-z_]+ phase=(inspect|open|turn|parse) total_ms=\d+ limit_ms=\d+ inspect_ms=\d+ open_ms=\d+ turn_ms=\d+ parse_ms=\d+ turn_first_event_ms=-?\d+ turn_events=\d+ stream_retries=\d+ last_event=[A-Za-z][A-Za-z0-9_/.-]*$`)
	cases := []struct {
		mode, result, phase string
		retries             int
	}{
		{fakeappserver.OKDefine, "ok", phaseParse, 0},
		{fakeappserver.RetryThenOK, "ok", phaseParse, 2},
		{fakeappserver.SignedOut, "not_signed_in", phaseInspect, 0},
		{fakeappserver.LeakMCP, ReasonToolExposed, phaseOpen, 0},
		{fakeappserver.ErrorText, ReasonProtocol, phaseOpen, 0},
		{fakeappserver.ToolUse, ReasonToolUsed, phaseTurn, 0},
		{fakeappserver.TurnFailed, ReasonTurnFailed, phaseTurn, 0},
		{fakeappserver.Crash, ReasonExited, phaseTurn, 0},
		{fakeappserver.Hang, ReasonTimeout, phaseTurn, 0},
		{fakeappserver.NotJSON, ReasonNotProposal, phaseParse, 0},
	}
	for _, c := range cases {
		t.Run(c.mode, func(t *testing.T) {
			var mu sync.Mutex
			var lines []string
			p := fake(c.mode)
			p.Timeout = 2 * time.Second
			p.Logf = func(f string, a ...any) {
				mu.Lock()
				defer mu.Unlock()
				lines = append(lines, fmt.Sprintf(f, a...))
			}
			_, _ = p.Plan(context.Background(), request)
			if len(lines) != 1 {
				t.Fatalf("want exactly one log line, got %q", lines)
			}
			l := lines[0]
			if !line.MatchString(l) {
				t.Fatalf("line not in the fixed format: %s", l)
			}
			for _, bad := range []string{"PRIVATE-REQUEST-TEXT", fakeappserver.SecretText, "fake:", "thr_", "turn_1", "/tmp", "iapi-planner"} {
				if strings.Contains(l, bad) {
					t.Fatalf("log line leaks %q: %s", bad, l)
				}
			}
			if !strings.Contains(l, " result="+c.result+" ") || !strings.Contains(l, " phase="+c.phase+" ") {
				t.Fatalf("want result=%s phase=%s: %s", c.result, c.phase, l)
			}
			if !strings.Contains(l, fmt.Sprintf(" stream_retries=%d ", c.retries)) {
				t.Fatalf("want stream_retries=%d: %s", c.retries, l)
			}
			if c.mode == fakeappserver.Hang && !strings.Contains(l, " limit_ms=2000 ") {
				t.Fatalf("timeout line should show the limit: %s", l)
			}
		})
	}
}

// A caller that goes away is not reported as the planner timing out.
func TestPlanCanceledByCallerIsNotATimeout(t *testing.T) {
	var got string
	p := fake(fakeappserver.Hang)
	p.Timeout = 30 * time.Second
	p.Logf = func(f string, a ...any) { got = fmt.Sprintf(f, a...) }
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(500*time.Millisecond, cancel)
	start := time.Now()
	if _, err := p.Plan(ctx, "x"); ReasonOf(err) != ReasonTimeout {
		t.Fatalf("err = %v", err)
	}
	if time.Since(start) > 10*time.Second {
		t.Fatal("cancel did not stop the call")
	}
	if !strings.Contains(got, " result=request_canceled ") {
		t.Fatalf("want request_canceled: %s", got)
	}
}
