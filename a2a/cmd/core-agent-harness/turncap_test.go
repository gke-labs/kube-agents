package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// loopingCalls is a model that calls a tool on every response, n times,
// before it answers: one that would loop for as long as it's let.
func loopingCalls(n int) []*genai.FunctionCall {
	calls := make([]*genai.FunctionCall, n)
	for i := range calls {
		calls[i] = &genai.FunctionCall{ID: fmt.Sprintf("c%d", i), Name: "list_dir", Args: map[string]any{"path": "."}}
	}
	return calls
}

// A turn's MaxTurns caps its model calls: a model that keeps calling tools
// makes exactly MaxTurns calls, and the turn ends failed with
// ReasonMaxTurns, the reason the worker reports as error_max_turns. Under
// the cap the turn answers as before, and a zero cap (an older worker) caps
// nothing.
func TestTheTurnCapStopsALoopingModelAtItsBudget(t *testing.T) {
	for _, c := range []struct {
		name      string
		maxTurns  int
		loop      int
		wantCalls int
		capped    bool
	}{
		{"capped", 3, 50, 3, true},
		{"a cap of one", 1, 50, 1, true},
		{"under the cap", 20, 3, 4, false},
		{"exactly at the cap", 4, 3, 4, false},
		{"no cap", 0, 30, 31, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := &fakeLLM{calls: loopingCalls(c.loop)}
			prev := newModel
			newModel = func(context.Context, string, bool) (adkmodel.LLM, error) { return f, nil }
			t.Cleanup(func() { newModel = prev })

			evs := runTurn(t, t.TempDir(), coreagentwire.Envelope{
				Message:  "list it",
				Policy:   coreagentwire.Policy{Tools: []string{"list_dir"}, Allow: []string{"list_dir:*"}},
				MaxTurns: c.maxTurns,
			})
			if f.n != c.wantCalls {
				t.Errorf("the model was called %d times, want %d", f.n, c.wantCalls)
			}
			res := evs[len(evs)-1]
			if res.Type != coreagentwire.TypeResult {
				t.Fatalf("last line %+v, want the result", res)
			}
			if c.capped {
				if !res.Failed || res.Reason != coreagentwire.ReasonMaxTurns {
					t.Errorf("result %+v, want failed with reason %q", res, coreagentwire.ReasonMaxTurns)
				}
				return
			}
			if res.Failed || res.Reason != "" || res.Text != "done" {
				t.Errorf("result %+v, want the answer", res)
			}
		})
	}
}

// A negative cap is refused, not read as none.
func TestANegativeTurnCapIsRefused(t *testing.T) {
	f := &fakeLLM{}
	prev := newModel
	newModel = func(context.Context, string, bool) (adkmodel.LLM, error) { return f, nil }
	t.Cleanup(func() { newModel = prev })
	evs := runTurnFailing(t, coreagentwire.Envelope{Message: "hi", MaxTurns: -1})
	res := evs[len(evs)-1]
	if res.Type != coreagentwire.TypeResult || !res.Failed || f.n != 0 {
		t.Errorf("result %+v after %d model calls, want a refusal before any", res, f.n)
	}
}

// A negative deadline is refused, not read as none.
func TestANegativeDeadlineIsRefused(t *testing.T) {
	f := &fakeLLM{}
	prev := newModel
	newModel = func(context.Context, string, bool) (adkmodel.LLM, error) { return f, nil }
	t.Cleanup(func() { newModel = prev })
	evs := runTurnFailing(t, coreagentwire.Envelope{Message: "hi", DeadlineSeconds: -5})
	res := evs[len(evs)-1]
	if res.Type != coreagentwire.TypeResult || !res.Failed || f.n != 0 {
		t.Errorf("result %+v after %d model calls, want a refusal before any", res, f.n)
	}
}

// Budget instruction states the turn's hard limits when advertised, and the
// late wrap-up notice fires at most once at 80% of MaxTurns.
func TestTheBudgetInstructionAndSingleLateTurnNotice(t *testing.T) {
	if got := budgetInstruction(0, 0); got != "" {
		t.Fatalf("budgetInstruction(0, 0) = %q, want empty", got)
	}
	if got := budgetInstruction(90, 1770); !strings.Contains(got, "90 model calls") || !strings.Contains(got, "1770 seconds") {
		t.Fatalf("budgetInstruction(90, 1770) = %q, want both limits", got)
	}

	pl, err := turnCapPlugin(10, 0)
	if err != nil {
		t.Fatal(err)
	}
	noticeCalls := []int{}
	for call := 1; call <= 10; call++ {
		req := &adkmodel.LLMRequest{Config: &genai.GenerateContentConfig{SystemInstruction: genai.NewContentFromText("base", genai.RoleUser)}}
		if _, err := pl.BeforeModelCallback()(nil, req); err != nil {
			t.Fatalf("call %d unexpected error: %v", call, err)
		}
		for _, p := range req.Config.SystemInstruction.Parts {
			if strings.Contains(p.Text, "Budget notice:") {
				noticeCalls = append(noticeCalls, call)
			}
		}
	}
	if len(noticeCalls) != 1 || noticeCalls[0] != 8 {
		t.Fatalf("late budget notice fired on calls %v, want once on call [8]", noticeCalls)
	}
}

// The late wrap-up notice also fires once when 80% of the wall-clock deadline
// has elapsed, even when MaxTurns has not been approached.
func TestTheLateNoticeFiresOnceAtEightyPercentOfDeadline(t *testing.T) {
	now := time.Unix(1000, 0)
	prev := budgetNow
	budgetNow = func() time.Time { return now }
	t.Cleanup(func() { budgetNow = prev })

	pl, err := turnCapPlugin(0, 100*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	var noticeCalls []int
	for i, step := range []time.Duration{0, 50 * time.Second, 80 * time.Second, 95 * time.Second} {
		now = time.Unix(1000, 0).Add(step)
		req := &adkmodel.LLMRequest{}
		if _, err := pl.BeforeModelCallback()(nil, req); err != nil {
			t.Fatalf("step %d unexpected error: %v", i, err)
		}
		if req.Config != nil && req.Config.SystemInstruction != nil {
			for _, p := range req.Config.SystemInstruction.Parts {
				if strings.Contains(p.Text, "Budget notice:") {
					noticeCalls = append(noticeCalls, i)
				}
			}
		}
	}
	if len(noticeCalls) != 1 || noticeCalls[0] != 2 {
		t.Fatalf("deadline notice fired on steps %v, want once on step [2]", noticeCalls)
	}
}

// runTurnFailing runs one turn that must exit non-zero, in a temporary
// directory, and returns its lines.
func runTurnFailing(t *testing.T, env coreagentwire.Envelope) []coreagentwire.Event {
	t.Helper()
	in, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	wd, _ := os.Getwd()
	if err := os.Chdir(t.TempDir()); err != nil {
		t.Fatal(err)
	}
	defer os.Chdir(wd)
	var out, errOut bytes.Buffer
	if code := run(context.Background(), []string{"--model", "gemini-2.5-flash"}, bytes.NewReader(append(in, '\n')), &out, &errOut); code == 0 {
		t.Fatalf("exit 0, want non-zero: %s", out.String())
	}
	var evs []coreagentwire.Event
	for _, line := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		var ev coreagentwire.Event
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("line %q: %v", line, err)
		}
		evs = append(evs, ev)
	}
	return evs
}
