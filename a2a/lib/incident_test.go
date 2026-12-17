package lib

import (
	"encoding/json"
	"testing"
)

// The bridge's answer on the incident route marks a kept row under the wire
// name rowKept, which the gateway and the bridge read across versions; an
// answer from before the field reads as not marked.
func TestTheKeptRowMarkOfAnIncidentAnswerHasItsWireName(t *testing.T) {
	t.Parallel()
	data, err := json.Marshal(IncidentKeepResult{Error: "kept", RowKept: true})
	if err != nil {
		t.Fatal(err)
	}
	if got, want := string(data), `{"ok":false,"error":"kept","rowKept":true}`; got != want {
		t.Fatalf("answer = %s, want %s", got, want)
	}
	var older IncidentKeepResult
	if err := json.Unmarshal([]byte(`{"ok":false,"error":"kept"}`), &older); err != nil || older.RowKept {
		t.Fatalf("an answer with no mark = %+v (%v), want it read as not marked", older, err)
	}
}
