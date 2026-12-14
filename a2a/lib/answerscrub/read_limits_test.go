package answerscrub

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

// The values read out of one string of a result (embeddedJSON) are
// shape-scanned against a budget of their own, so a large one doesn't leave
// a later string of the same result without its shape scan: the credential
// line in the second string is still caught (#8924). A JSON array keeps the
// strings in order.
func TestAnEmbeddedValueLeavesALaterStringItsScanBudget(t *testing.T) {
	big, err := json.Marshal(map[string]any{"kind": "ConfigMap", "data": map[string]string{"blob": strings.Repeat("x ", 3*toolResultScanCap/10)}})
	if err != nil {
		t.Fatal(err)
	}
	first := "Secret check:\n" + string(big) + "\n" + strings.Repeat("a log line with nothing in it\n", toolResultScanCap/300)
	if len(first) >= toolResultScanCap || len(first)+len(big) <= toolResultScanCap {
		t.Fatalf("the first string (%d bytes) and its value (%d) must together pass the scan cap (%d), the string alone not", len(first), len(big), toolResultScanCap)
	}
	raw, err := json.Marshal([]string{first, "password: " + synthEveryB})
	if err != nil {
		t.Fatal(err)
	}
	var s Seen
	s.CollectToolResult(raw)
	if !s.Has(synthEveryB) {
		t.Errorf("the credential line in the later string is not tracked: the embedded value used up its scan budget")
	}
}

// A YAML Secret is read as far into a string as a JSON one is
// (toolResultParseCap), not only within the shape scan's first part of it:
// a Secret printed after more than a MiB of log is still read (#8924).
func TestAYAMLSecretAfterALongLogIsRead(t *testing.T) {
	stdout := strings.Repeat("a log line with nothing in it\n", (toolResultScanCap/30)+1000) + secretYAML("app-db", synthEveryC)
	if len(stdout) <= toolResultScanCap || len(stdout) >= toolResultParseCap {
		t.Fatalf("the text (%d bytes) must fall between the scan cap (%d) and the parse cap (%d)", len(stdout), toolResultScanCap, toolResultParseCap)
	}
	var s Seen
	s.CollectToolResult(stdoutResult(t, stdout))
	if !s.Has(synthEveryC) {
		t.Errorf("a YAML Secret after %d bytes of log is not tracked", len(stdout)-len(secretYAML("app-db", synthEveryC)))
	}
}

// The YAML reader's list-item reads stay within yamlItemWork times a
// document's lines: a run of items each indented past the last would make
// every item take every line after it, which grows with the square of the
// lines, so the bound must hold it (#8924). The document's own scope and a
// List's Secrets in kubectl's shape are still read.
func TestYAMLListItemReadsAreBounded(t *testing.T) {
	var b strings.Builder
	b.WriteString("kind: Secret\ndata:\n  password: " + b64(synthEveryA) + "\n")
	const items = 2000
	for k := 1; k <= items; k++ {
		b.WriteString(strings.Repeat(" ", 2*k) + "- x\n")
	}
	doc := b.String()
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	lines := strings.Count(doc, "\n") + 1
	if got := c.yamlSecrets(doc); got > yamlItemWork*lines {
		t.Errorf("the item reads took %d lines of a %d-line document, past %d times its lines", got, lines, yamlItemWork)
	}
	if !c.set.Has(synthEveryA) {
		t.Errorf("the document's own Secret is not tracked")
	}

	// kubectl's List of Secrets is read whole, well inside the bound. Thirty
	// of them, so their values fit one result's allowance in the set.
	var list strings.Builder
	list.WriteString("apiVersion: v1\nkind: List\nitems:\n")
	for i := 0; i < 30; i++ {
		list.WriteString("- apiVersion: v1\n  kind: Secret\n  metadata:\n    name: s" + fmt.Sprint(i) + "\n  type: Opaque\n  data:\n    password: " + b64(fmt.Sprintf("synthetic-list-%04d", i)) + "\n")
	}
	lc := toolResultCollector{set: &Seen{}}
	lc.yamlSecrets(list.String())
	for _, i := range []int{0, 29} {
		if v := fmt.Sprintf("synthetic-list-%04d", i); !lc.set.Has(v) {
			t.Errorf("item %d of a List of Secrets is not tracked", i)
		}
	}
}
