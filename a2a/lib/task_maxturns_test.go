package lib

import (
	"encoding/json"
	"strings"
	"testing"
)

// A taskParameters part carried only for a schedule's maxTurns round-trips,
// and its parameters object is written empty, never null (#8121).
func TestATaskParametersPartCarriesMaxTurns(t *testing.T) {
	t.Parallel()
	p, err := TaskParametersPart(TaskParameters{MaxTurns: 7})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(p.Data), `"parameters":{}`) || strings.Contains(string(p.Data), `"parameters":null`) {
		t.Errorf("part %s: want an empty parameters object", p.Data)
	}
	got, ok, err := TaskParametersOf([]Part{{Kind: "text", Text: "x"}, p})
	if err != nil || !ok || got.MaxTurns != 7 || got.Parameters == nil || len(got.Parameters) != 0 {
		t.Fatalf("TaskParametersOf = %+v, %v, %v; want maxTurns 7 and no parameters", got, ok, err)
	}
	// Zero is none, and is left off the wire.
	p, err = TaskParametersPart(TaskParameters{Parameters: map[string]string{"cluster": "c1"}})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(p.Data), "maxTurns") {
		t.Errorf("part %s carries maxTurns for none", p.Data)
	}
}

// A reader from before the field, a dispatcher or worker one release back,
// accepts a part the gateway writes for maxTurns alone: it decodes the part
// laxly, ignoring maxTurns, and finds the parameters object it requires.
// This is that reader's decode, on its own copy of the struct as it was.
func TestAReaderFromBeforeMaxTurnsAcceptsThePart(t *testing.T) {
	t.Parallel()
	p, err := TaskParametersPart(TaskParameters{MaxTurns: 7})
	if err != nil {
		t.Fatal(err)
	}
	var wrapped map[string]json.RawMessage
	if err := json.Unmarshal(p.Data, &wrapped); err != nil {
		t.Fatal(err)
	}
	var old struct {
		Parameters      map[string]string `json:"parameters"`
		ChangeRequested bool              `json:"changeRequested,omitempty"`
	}
	if err := json.Unmarshal(wrapped[taskParametersKey], &old); err != nil {
		t.Fatalf("the older reader's decode failed: %v", err)
	}
	// TaskParametersOf one release back refuses a part whose parameters
	// object is missing or null ("the part carries no parameters object").
	if old.Parameters == nil {
		t.Fatalf("part %s: the older reader finds no parameters object and refuses the task", p.Data)
	}
}

func TestATasksMaxTurnsIsHeldToTheTriggersBounds(t *testing.T) {
	t.Parallel()
	for _, n := range []int32{-1, TriggerSubmitMaxTurnsMax + 1} {
		if _, err := TaskParametersPart(TaskParameters{MaxTurns: n}); err == nil {
			t.Errorf("TaskParametersPart took maxTurns %d", n)
		}
		data, _ := json.Marshal(map[string]any{taskParametersKey: map[string]any{"parameters": map[string]string{}, "maxTurns": n}})
		if _, _, err := TaskParametersOf([]Part{{Kind: "data", Data: data}}); err == nil {
			t.Errorf("TaskParametersOf took maxTurns %d", n)
		}
	}
	for _, n := range []int32{0, 1, TriggerSubmitMaxTurnsMax} {
		if _, err := TaskParametersPart(TaskParameters{MaxTurns: n}); err != nil {
			t.Errorf("maxTurns %d: %v", n, err)
		}
	}
}
