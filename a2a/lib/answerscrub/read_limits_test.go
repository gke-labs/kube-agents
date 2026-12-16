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

// nestedItems is a run of n list items, each indented past the last, none a
// Secret: the shape that made every item read every line below it.
func nestedItems(n int, below string) string {
	var b strings.Builder
	for k := 1; k <= n; k++ {
		b.WriteString(strings.Repeat(" ", 2*k) + "- x\n")
	}
	b.WriteString(below)
	return b.String()
}

// A Secret item after a long run of nested items that aren't Secrets is still
// read, and reading it costs its own bytes alone: only an item whose own kind
// is Secret is read, so the run ahead of it uses up nothing (#8924).
func TestASecretItemAfterARunOfNestedItemsIsRead(t *testing.T) {
	secretItem := "- apiVersion: v1\n  kind: Secret\n  data:\n    password: " + b64(synthEveryA) + "\n"
	doc := "apiVersion: v1\nkind: List\nitems:\n" + nestedItems(2000, "") + secretItem
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	got := c.yamlSecrets(doc)
	if !c.set.Has(synthEveryA) {
		t.Errorf("the Secret item after the run is not tracked")
	}
	if got > len(secretItem) {
		t.Errorf("the item reads took %d bytes, past the Secret item's own %d: the run's items were read", got, len(secretItem))
	}
}

// One very long line under many nested items costs no more than the pass over
// it: the items aren't Secrets, so none of them reads it (#8924).
func TestALongLineUnderNestedItemsIsNotReadOncePerItem(t *testing.T) {
	long := strings.Repeat(" ", 2*600+2) + strings.Repeat("y", 4<<20) + "\n"
	doc := "kind: Secret\ndata:\n  password: " + b64(synthEveryB) + "\nitems:\n" + nestedItems(600, long)
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got != 0 {
		t.Errorf("the item reads took %d bytes: items that aren't Secrets were read", got)
	}
	if !c.set.Has(synthEveryB) {
		t.Errorf("the document's own Secret is not tracked")
	}
}

// Secret items nested in one another are read linearly: each one here is the
// value of the last one's data key, so each line is read for at most two items
// (the outermost Secret and the innermost one embedded in its data), blank
// lines included, however deep they nest (#8924). Nested under a key that isn't
// data, each line is read once. kubectl's List of Secrets is read whole.
func TestYAMLSecretItemsReadEachLineAtMostTwice(t *testing.T) {
	var b strings.Builder
	b.WriteString("kind: List\nitems:\n")
	const items = 1500
	for k := 0; k < items; k++ {
		indent := strings.Repeat(" ", 2*k)
		b.WriteString(indent + "- kind: Secret\n" + indent + "  data:\n" + indent + "    k: " + b64("v") + "\n")
	}
	doc := b.String()
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > 2*(len(doc)+1) {
		t.Errorf("the item reads took %d bytes of a %d-byte document: a line was read more than twice", got, len(doc))
	}
	outside := strings.ReplaceAll(doc, "  data:\n", "  spec:\n")
	if got := c.yamlSecrets(outside); got > len(outside)+1 {
		t.Errorf("nested under spec, the item reads took %d bytes of a %d-byte document: a line was read more than once", got, len(outside))
	}

	// Thirty Secrets, so their values fit one result's allowance in the set.
	var list strings.Builder
	list.WriteString("apiVersion: v1\nkind: List\nitems:\n")
	for i := 0; i < 30; i++ {
		list.WriteString("- apiVersion: v1\n  kind: Secret\n  metadata:\n    name: s" + fmt.Sprint(i) + "\n  type: Opaque\n  data:\n    password: " + b64(fmt.Sprintf("synthetic-list-%04d", i)) + "\n")
	}
	lc := toolResultCollector{set: &Seen{}}
	if got := lc.yamlSecrets(list.String()); got >= len(list.String()) {
		t.Errorf("a List of Secrets took %d bytes of item reads for %d bytes: more than once over", got, len(list.String()))
	}
	for _, i := range []int{0, 29} {
		if v := fmt.Sprintf("synthetic-list-%04d", i); !lc.set.Has(v) {
			t.Errorf("item %d of a List of Secrets is not tracked", i)
		}
	}
}

// The Secret items after a deep run of nested Secret items are all read: no
// item's read is cut short by the ones ahead of it (#8924, toshiowang's probe).
func TestSecretItemsAfterNestedSecretItemsAreTracked(t *testing.T) {
	var b strings.Builder
	b.WriteString("kind: List\nitems:\n")
	for k := 0; k < 1500; k++ {
		b.WriteString(strings.Repeat(" ", 2*k) + "- kind: Secret\n")
	}
	late := make([]string, 5)
	for i := range late {
		late[i] = fmt.Sprintf("synthetic-late-%04d", i)
		b.WriteString("- apiVersion: v1\n  kind: Secret\n  data:\n    password: " + b64(late[i]) + "\n")
	}
	doc := b.String()
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > len(doc)+1 {
		t.Errorf("the item reads took %d bytes of a %d-byte document", got, len(doc))
	}
	for i, v := range late {
		if !c.set.Has(v) {
			t.Errorf("late Secret item %d is not tracked", i)
		}
	}
}

// A long run of blank lines under nested Secret items is passed over once, not
// once per item (#8924, toshiowang's probe).
func TestABlankRunUnderNestedSecretItemsIsReadOnce(t *testing.T) {
	var b strings.Builder
	b.WriteString("kind: List\nitems:\n")
	for k := 0; k < 200; k++ {
		b.WriteString(strings.Repeat(" ", 2*k) + "- kind: Secret\n")
	}
	b.WriteString(strings.Repeat("\n", 500000))
	b.WriteString("- apiVersion: v1\n  kind: Secret\n  data:\n    password: " + b64(synthEveryA) + "\n")
	doc := b.String()
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > len(doc)+1 {
		t.Errorf("the item reads took %d bytes of a %d-byte document: the blank run was read more than once", got, len(doc))
	}
	if !c.set.Has(synthEveryA) {
		t.Errorf("the Secret item after the blank run is not tracked")
	}
}

// A List of Lists of Secrets, the shape of nested kubectl output, is read in
// full, every Secret at its depth, each line once (#8924).
func TestAListOfListsOfSecretsIsReadInFull(t *testing.T) {
	var b strings.Builder
	b.WriteString("apiVersion: v1\nkind: List\nitems:\n")
	var want []string
	for l := 0; l < 3; l++ {
		b.WriteString("- apiVersion: v1\n  kind: List\n  items:\n")
		for i := 0; i < 10; i++ {
			v := fmt.Sprintf("synthetic-nested-%d-%02d", l, i)
			want = append(want, v)
			b.WriteString("  - apiVersion: v1\n    kind: Secret\n    metadata:\n      name: s" + fmt.Sprint(i) +
				"\n    type: Opaque\n\n    data:\n      password: " + b64(v) + "\n")
		}
	}
	doc := b.String()
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > len(doc)+1 {
		t.Errorf("the item reads took %d bytes of a %d-byte document", got, len(doc))
	}
	for _, v := range want {
		if !c.set.Has(v) {
			t.Errorf("%s is not tracked", v)
		}
	}
}

// A "- " line inside a Secret item's stringData block scalar opens no item of
// its own for the read: the lines under it stay the Secret's (#8924).
func TestALineUnderADashInAStringDataBlockIsRead(t *testing.T) {
	doc := "kind: List\nitems:\n- apiVersion: v1\n  kind: Secret\n  stringData:\n    config.yaml: |\n" +
		"      users:\n      - name: admin\n        password: " + synthEveryA + "\n    token: " + synthEveryB + "\n"
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > len(doc)+1 {
		t.Errorf("the item reads took %d bytes of a %d-byte document", got, len(doc))
	}
	for _, v := range []string{synthEveryA, synthEveryB} {
		if !c.set.Has(v) {
			t.Errorf("%s is not tracked", v)
		}
	}
}

// A "- kind: Secret" line inside a Secret item's stringData block scalar is
// text of that Secret's value, not a Secret of its own: the lines under it
// stay the outer Secret's, which reads them as main did (#8924, bnaylor).
func TestASecretLineInsideAStringDataBlockStaysTheOuterSecrets(t *testing.T) {
	doc := "apiVersion: v1\nkind: List\nitems:\n- apiVersion: v1\n  kind: Secret\n  stringData:\n    manifest.yaml: |\n" +
		"      - kind: Secret\n        password: " + synthEveryA + "\n    token: " + synthEveryB + "\n"
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > 2*(len(doc)+1) {
		t.Errorf("the item reads took %d bytes of a %d-byte document, past twice its size", got, len(doc))
	}
	for _, v := range []string{synthEveryA, synthEveryB} {
		if !c.set.Has(v) {
			t.Errorf("%s is not tracked", v)
		}
	}
}

// toshiowang's two kubectl-get-secrets shapes: a Secret whose stringData block
// scalar holds YAML with a list item reading kind: Secret at its own column.
// The outer Secret reads every line of its value, as main did (#8924).
func TestKubectlSecretsWithAKindSecretLineInStringDataAreTracked(t *testing.T) {
	for _, tc := range []struct{ name, value, block string }{
		{"values.yaml", "synthetic-dbpass-value",
			"    values.yaml: |\n      credentials:\n      - name: db\n        kind: Secret\n        dbpass: synthetic-dbpass-value\n"},
		{"manifests.yaml", "synthetic-note-value",
			"    manifests.yaml: |\n      - apiVersion: v1\n        kind: Secret\n        metadata:\n          name: x\n" +
				"          annotations:\n            note: synthetic-note-value\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			doc := "apiVersion: v1\nkind: List\nitems:\n- apiVersion: v1\n  kind: Secret\n  metadata:\n    name: app\n" +
				"  type: Opaque\n  stringData:\n" + tc.block
			c := toolResultCollector{set: &Seen{}}
			c.yamlSecrets(doc)
			if !c.set.Has(tc.value) {
				t.Errorf("%s is not tracked", tc.value)
			}
		})
	}
}

// A Secret manifest embedded in another Secret's stringData is also read as a
// Secret of its own, as main read it: its data entries are decoded, and its own
// stringData entries kept whole (#8924).
func TestASecretEmbeddedInAStringDataBlockIsReadAsItsOwnToo(t *testing.T) {
	decoded := "synthetic-embedded-password"
	doc := "kind: List\nitems:\n- kind: Secret\n  stringData:\n    manifest.yaml: |\n" +
		"      - kind: Secret\n        data:\n          password: " + b64(decoded) + "\n"
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > 2*(len(doc)+1) {
		t.Errorf("the item reads took %d bytes of a %d-byte document, past twice its size", got, len(doc))
	}
	if !c.set.Has(decoded) {
		t.Errorf("the embedded Secret's data value is not tracked decoded")
	}
}

// Secrets embedded in one another's data blocks, deeply, are read for at most
// two items a line: the outermost Secret, whose data holds them all, and the
// innermost Secret embedded there that holds the line.
func TestSecretsEmbeddedInDataBlocksAreReadAtMostTwice(t *testing.T) {
	var b strings.Builder
	b.WriteString("kind: List\nitems:\n")
	for k := 0; k < 800; k++ {
		indent := strings.Repeat(" ", 4*k)
		b.WriteString(indent + "- kind: Secret\n" + indent + "  stringData:\n" + indent + "    k: v\n")
	}
	doc := b.String()
	if len(doc) >= toolResultParseCap {
		t.Fatalf("the document (%d bytes) must fit the parse cap (%d)", len(doc), toolResultParseCap)
	}
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got > 2*(len(doc)+1) {
		t.Errorf("the item reads took %d bytes of a %d-byte document, past twice its size", got, len(doc))
	}
}

// A Secret embedded three deep, through two stringData blocks, is still read
// as its own: its data value is tracked decoded (#8924).
func TestASecretEmbeddedThreeDeepIsReadAsItsOwn(t *testing.T) {
	decoded := "synthetic-third-level"
	doc := "kind: List\nitems:\n- kind: Secret\n  stringData:\n    a.yaml: |\n" +
		"      - kind: Secret\n        stringData:\n          b.yaml: |\n" +
		"            - kind: Secret\n              data:\n                password: " + b64(decoded) + "\n"
	c := toolResultCollector{set: &Seen{}}
	c.yamlSecrets(doc)
	if !c.set.Has(decoded) {
		t.Errorf("the innermost embedded Secret's data value is not tracked decoded")
	}
}

// A Secret nested in a non-data field of another Secret keeps its own lines,
// as on main, and an item nested in it that isn't a Secret gives its lines to
// it, not to the outermost Secret (#8924, bnaylor and toshiowang).
func TestASecretInANonDataFieldOwnsItsOwnLines(t *testing.T) {
	inner := "synthetic-inner-value"
	doc := "kind: List\nitems:\n- apiVersion: v1\n  kind: Secret\n  metadata:\n    things:\n" +
		"    - kind: Secret\n      data:\n        - x: y\n          password: " + b64(inner) + "\n"
	c := toolResultCollector{set: &Seen{}}
	c.yamlSecrets(doc)
	if !c.set.Has(inner) {
		t.Errorf("the nested Secret's own data entry is not tracked")
	}
}

// The item reads count every line an item holds, blank and comment lines too,
// once each and nothing more (#8924, toshiowang's surviving mutant).
func TestTheItemReadsCountEveryLineOnce(t *testing.T) {
	item := "- kind: Secret\n\n  # a comment\n  data:\n\n    k: " + b64("v") + "\n"
	doc := "kind: List\nitems:\n" + item
	c := toolResultCollector{set: &Seen{}}
	if got := c.yamlSecrets(doc); got != len(item) {
		t.Errorf("the item reads took %d bytes, want the item's %d", got, len(item))
	}
}

// A value read out of a value already being read draws from the embedded
// budget too, not from what is left of the result's own: a nested read that
// swapped the budgets back would let a large inner value starve the result's
// later string (#8924).
func TestANestedEmbeddedValueDrawsOnTheEmbeddedBudget(t *testing.T) {
	inner, err := json.Marshal(map[string]any{"kind": "ConfigMap", "data": map[string]string{"blob": strings.Repeat("x ", 3*toolResultScanCap/10)}})
	if err != nil {
		t.Fatal(err)
	}
	outer, err := json.Marshal(map[string]any{"kind": "ConfigMap", "data": map[string]string{"log": "Secret note:\n" + string(inner)}})
	if err != nil {
		t.Fatal(err)
	}
	first := "Secret check:\n" + string(outer) + "\n"
	if len(first) >= toolResultScanCap || len(first)+len(inner) <= toolResultScanCap {
		t.Fatalf("the first string (%d bytes) and its inner value (%d) must together pass the scan cap (%d), the string alone not", len(first), len(inner), toolResultScanCap)
	}
	raw, err := json.Marshal([]string{first, "password: " + synthEveryB})
	if err != nil {
		t.Fatal(err)
	}
	var s Seen
	s.CollectToolResult(raw)
	if !s.Has(synthEveryB) {
		t.Errorf("the credential line in the later string is not tracked: the nested value drew on the result's own budget")
	}
}
