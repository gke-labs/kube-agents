package lib

import (
	"encoding/json"
	"testing"
)

// A usage part carries the turn's web search count beside its token
// figures: it round-trips, a zero is omitted, and the turns of a task sum.
func TestUsageCarriesWebSearches(t *testing.T) {
	t.Parallel()
	in := Usage{Model: "m", InputTokens: 10, OutputTokens: 2, WebSearches: 3}
	p, err := UsagePart(in)
	if err != nil {
		t.Fatal(err)
	}
	var keys map[string]json.RawMessage
	if err := json.Unmarshal(p.Data, &keys); err != nil {
		t.Fatal(err)
	}
	if string(keys["webSearches"]) != "3" {
		t.Errorf("the part's webSearches is %s, want 3: %s", keys["webSearches"], p.Data)
	}
	if got, ok := UsageOf(p); !ok || got != in {
		t.Fatalf("UsageOf = %+v, %v; want %+v", got, ok, in)
	}

	none, err := UsagePart(Usage{InputTokens: 10, OutputTokens: 2})
	if err != nil {
		t.Fatal(err)
	}
	keys = nil
	if err := json.Unmarshal(none.Data, &keys); err != nil {
		t.Fatal(err)
	}
	if _, present := keys["webSearches"]; present {
		t.Errorf("webSearches present on a turn with no search: %s", none.Data)
	}

	total := UsageTotal([]Usage{{InputTokens: 10, WebSearches: 3}, {InputTokens: 5}, {InputTokens: 1, WebSearches: 2}})
	if want := (Usage{InputTokens: 16, WebSearches: 5}); total != want {
		t.Fatalf("UsageTotal = %+v, want %+v", total, want)
	}
}

// A search count alone does not make a part usage, and a negative count is
// refused like any negative figure.
func TestUsageWebSearchesAloneOrNegativeIsNotUsage(t *testing.T) {
	t.Parallel()
	if _, err := UsagePart(Usage{Model: "m", WebSearches: 3}); err == nil {
		t.Error("UsagePart accepted a usage whose only figure is a search count")
	}
	if _, err := UsagePart(Usage{InputTokens: 1, WebSearches: -1}); err == nil {
		t.Error("UsagePart accepted a negative search count")
	}
	for _, raw := range []string{`{"webSearches":3}`, `{"inputTokens":1,"webSearches":-1}`} {
		if u, ok := UsageOf(Part{Kind: "data", Data: json.RawMessage(raw)}); ok {
			t.Errorf("%s read as usage: %+v", raw, u)
		}
	}
}
