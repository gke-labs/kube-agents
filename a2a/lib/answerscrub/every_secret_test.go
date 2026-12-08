package answerscrub

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// Synthetic values only.
const (
	synthEveryA = "synthetic-every-0011"
	synthEveryB = "synthetic-every-0012"
	synthEveryC = "synthetic-every-0013"
)

// stdoutResult is a core-agent bash result: the tool's function response.
func stdoutResult(t *testing.T, stdout string) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(map[string]any{"exit_code": 0, "stdout": stdout, "stderr": ""})
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func secretListJSON(t *testing.T, listKind string, itemKind bool, values ...string) string {
	t.Helper()
	var items []any
	for i, v := range values {
		item := map[string]any{
			"metadata": map[string]any{"name": "app-" + string(rune('a'+i)), "namespace": "prod"},
			"type":     "Opaque",
			"data":     map[string]string{"password": b64(v)},
		}
		if itemKind {
			item["apiVersion"], item["kind"] = "v1", "Secret"
		}
		items = append(items, item)
	}
	raw, err := json.MarshalIndent(map[string]any{"apiVersion": "v1", "kind": listKind, "items": items}, "", "    ")
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func secretYAML(name, value string) string {
	return "apiVersion: v1\nkind: Secret\nmetadata:\n  name: " + name + "\n  namespace: prod\ntype: Opaque\ndata:\n  password: " + b64(value) + "\n"
}

// Every Secret object a tool printed is read, wherever in its output it
// starts and however many there are: alone, before or after other lines,
// several in a row, a List of them, and YAML documents after a separator.
func TestEverySecretObjectInAToolsOutputIsRead(t *testing.T) {
	one := func(v string) string { return secretJSON(t, "Opaque", map[string]string{"password": v}) }
	for name, tc := range map[string]struct {
		stdout string
		want   []string
	}{
		"a manifest alone":                     {one(synthEveryA), []string{synthEveryA}},
		"a manifest, then a line":              {one(synthEveryA) + "\nsecret/app-db fetched\n", []string{synthEveryA}},
		"a line, then a manifest":              {"Warning: v1 Secret is read\n" + one(synthEveryA), []string{synthEveryA}},
		"lines, then a manifest, then a line":  {"step 1\nstep 2\n" + one(synthEveryA) + "\ndone\n", []string{synthEveryA}},
		"a line, then two manifests":           {"two of them:\n" + one(synthEveryA) + "\n" + one(synthEveryB), []string{synthEveryA, synthEveryB}},
		"manifests between lines":              {"first\n" + one(synthEveryA) + "\nsecond\n" + one(synthEveryB) + "\nend\n", []string{synthEveryA, synthEveryB}},
		"a line, then a List of Secrets":       {"listing:\n" + secretListJSON(t, "List", true, synthEveryA, synthEveryB), []string{synthEveryA, synthEveryB}},
		"a line, then the API's SecretList":    {"raw:\n" + secretListJSON(t, "SecretList", false, synthEveryA, synthEveryB), []string{synthEveryA, synthEveryB}},
		"a line, then a manifest cut short":    {"cut:\n" + one(synthEveryA)[:strings.Index(one(synthEveryA), `"metadata"`)], []string{synthEveryA}},
		"a line, then a YAML Secret":           {"Warning: something\n" + secretYAML("app-a", synthEveryA), []string{synthEveryA}},
		"YAML documents after separators":      {"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n---\n" + secretYAML("app-a", synthEveryA) + "---\n" + secretYAML("app-b", synthEveryB), []string{synthEveryA, synthEveryB}},
		"a line, then YAML documents":          {"exported:\n---\n" + secretYAML("app-a", synthEveryA) + "---\n" + secretYAML("app-b", synthEveryB) + "---\n" + secretYAML("app-c", synthEveryC), []string{synthEveryA, synthEveryB, synthEveryC}},
		"a JSON manifest, then a YAML Secret":  {one(synthEveryA) + "\n---\n" + secretYAML("app-b", synthEveryB), []string{synthEveryA, synthEveryB}},
		"a line, then a JSON array of Secrets": {"array:\n[" + one(synthEveryA) + "," + one(synthEveryB) + "]", []string{synthEveryA, synthEveryB}},
	} {
		t.Run(name, func(t *testing.T) {
			var s Seen
			s.CollectToolResult(stdoutResult(t, tc.stdout))
			for _, v := range tc.want {
				if !s.Has(v) {
					t.Errorf("%q is not tracked from:\n%s", v, tc.stdout)
				}
				if got := Scrub("the value is "+v+".", &s); strings.Contains(got, v) {
					t.Errorf("an answer repeating %q kept it: %q", v, got)
				}
			}
		})
	}
}

// A Secret after many other lines that open JSON is still read: lines that
// decode (past the starts tried one by one, the rest is scanned whole), and
// a line that doesn't, with an unclosed quote that would throw a scan of
// everything after it off.
func TestASecretAfterManyOrBadJSONLinesIsRead(t *testing.T) {
	one := secretJSON(t, "Opaque", map[string]string{"password": synthEveryA})
	many := func(n int) string {
		var b strings.Builder
		b.WriteString("events:\n")
		for i := 0; i < n; i++ {
			// A text line after each, so each value is its own try.
			b.WriteString(`{"event":"tick","n":1}` + "\nnext\n")
		}
		return b.String()
	}
	for name, stdout := range map[string]string{
		"after 100 lines that decode":                many(100) + one,
		"after 400 lines that decode, past the cap":  many(400) + one,
		"after a line with an unclosed quote":        "log:\n{\"msg\": \"unterminated\n" + one,
		"after an unclosed quote, then another line": "log:\n[\"half\nnot json\n" + one + "\ndone\n",
		// Text that opens with a brace but isn't one JSON value.
		"after a first line that opens a bracket and isn't JSON": "[INFO] reading \"app-db\n" + one,
		"after a template line":                                  "{{ template \"x }}\n" + one,
		"later on the first line, after a value":                 "{\"a\":1} then " + compact(t, one),
		// Indented, after an indented bad line.
		"indented, after an indented unclosed quote": "log:\n  {\"msg\": \"unterminated\n  " + strings.ReplaceAll(one, "\n", "\n  "),
		// Two values on one line, and one straight after another.
		"second of two values on one line": "pair:\n{\"a\":1} " + compact(t, one),
		"indented, straight after a value": "pair:\n  {\"a\":1}\n  " + strings.ReplaceAll(one, "\n", "\n  "),
		// Past the per-line tries, but one bad line among the first lines:
		// the lines must still be tried one by one there.
		"after lines that decode with a bad one among them": "events:\n{\"n\":1}\nnext\n{\"msg\": \"unterminated\nnext\n{\"n\":2}\nnext\n" + one,
	} {
		t.Run(name, func(t *testing.T) {
			var s Seen
			s.CollectToolResult(stdoutResult(t, stdout))
			if !s.Has(synthEveryA) {
				t.Errorf("the Secret's value is not tracked")
			}
		})
	}
}

// compact is a JSON text on one line.
func compact(t *testing.T, s string) string {
	t.Helper()
	var b strings.Builder
	var v any
	if err := json.Unmarshal([]byte(s), &v); err != nil {
		t.Fatal(err)
	}
	out, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	b.Write(out)
	return b.String()
}

// A Secret printed after a long log, past the shape scan's first part of the
// text, is still read.
func TestASecretAfterALongLogIsRead(t *testing.T) {
	one := secretJSON(t, "Opaque", map[string]string{"password": synthEveryC})
	stdout := strings.Repeat("a log line with nothing in it\n", (toolResultScanCap/30)+1000) + one
	var s Seen
	s.CollectToolResult(stdoutResult(t, stdout))
	if !s.Has(synthEveryC) {
		t.Errorf("a Secret after %d bytes of log is not tracked", len(stdout)-len(one))
	}
}

// Reading the values after the text's own lines doesn't use up the scan
// budget the text's shape rules read it with: a credential line after a
// large value is still caught.
func TestEmbeddedValuesLeaveTheTextsScanBudget(t *testing.T) {
	big, err := json.Marshal(map[string]any{"kind": "ConfigMap", "data": map[string]string{"blob": strings.Repeat("x ", toolResultScanCap/3)}})
	if err != nil {
		t.Fatal(err)
	}
	stdout := "Secret check:\n" + string(big) + "\npassword: " + synthEveryB + "\n"
	if len(stdout) >= toolResultScanCap {
		t.Fatalf("the text (%d bytes) must fit the scan cap (%d) for this to test the budget", len(stdout), toolResultScanCap)
	}
	var s Seen
	s.CollectToolResult(stdoutResult(t, stdout))
	if !s.Has(synthEveryB) {
		t.Errorf("the credential line after the value is not tracked")
	}
}

// What isn't a Secret stays out: a ConfigMap's data after a line, and a
// line that only opens a brace.
func TestOtherObjectsAfterALineAreNotReadAsSecrets(t *testing.T) {
	cm, err := json.Marshal(map[string]any{"apiVersion": "v1", "kind": "ConfigMap", "data": map[string]string{"setting": b64(synthEveryC)}})
	if err != nil {
		t.Fatal(err)
	}
	for name, stdout := range map[string]string{
		"a ConfigMap after a line":   "a Secret? no:\n" + string(cm),
		"a brace that opens nothing": "Secret {\nnot json\n{ also not",
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, stdout))
		if s.Has(b64(synthEveryC)) || s.Has(synthEveryC) {
			t.Errorf("%s: a value that is no Secret's data is tracked", name)
		}
	}
}

// Reading objects after other lines stays linear: many lines that open a
// brace and decode to nothing, then a long one that never closes.
func TestEmbeddedObjectsAreReadInLinearTime(t *testing.T) {
	var b strings.Builder
	b.WriteString("Secret listing\n")
	for i := 0; i < 20000; i++ {
		b.WriteString("{ not json\n[1]\n")
	}
	b.WriteString(strings.Repeat("[", 1<<20))
	start := time.Now()
	var s Seen
	s.CollectToolResult(stdoutResult(t, b.String()))
	// About two seconds, the same as the scan before embedded objects were
	// read: the read decodes each byte at most twice.
	if d := time.Since(start); d > 30*time.Second {
		t.Errorf("a %d-byte result took %v", b.Len(), d)
	}
}
