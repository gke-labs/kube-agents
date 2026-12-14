package answerscrub

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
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
	// A Secret whose first data value is cut mid-line: the next pair is read as a pair.
	cutValue := "log:\n{\"kind\":\"Secret\",\"data\":{\n  \"a\": \"QUJD\n  \"b\": \"" + base64.StdEncoding.EncodeToString([]byte(synthEveryA)) + "\",\n  \"c\": \"" + base64.StdEncoding.EncodeToString([]byte(synthEveryB)) + "\"\n}}\n"
	nested0 := "log:\n{\n\"kind\": \"Secret\",\n\"metadata\":\n{\"name\": \"app-db\"},\n\"data\":\n{\"password\": \"" + base64.StdEncoding.EncodeToString([]byte(synthEveryA)) + "\"}\n}\n"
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
		// The same after a line of text, so the whole-text scan does not run.
		"later on a line, after a value and text, after another line": "log:\n{\"a\":1} then " + compact(t, one),
		// Indented, after an indented bad line.
		"indented, after an indented unclosed quote": "log:\n  {\"msg\": \"unterminated\n  " + strings.ReplaceAll(one, "\n", "\n  "),
		// Two values on one line, and one straight after another.
		"second of two values on one line": "pair:\n{\"a\":1} " + compact(t, one),
		"indented, straight after a value": "pair:\n  {\"a\":1}\n  " + strings.ReplaceAll(one, "\n", "\n  "),
		// Past the per-line tries, but one bad line among the first lines:
		// the lines must still be tried one by one there.
		"after lines that decode with a bad one among them": "events:\n{\"n\":1}\nnext\n{\"msg\": \"unterminated\nnext\n{\"n\":2}\nnext\n" + one,
		// Past the per-line tries the rest is scanned in one piece: a stray
		// quote there must not pair with a later line's.
		"past the cap, after a line with an unclosed quote":             many(400) + "{\"msg\": \"unterminated\n" + one,
		"past the cap, after an unclosed quote and a quoted word":       many(400) + "{\"msg\": \"unterminated\nsee \"x\" here\n" + one,
		"past the cap, after an unclosed quote ending in a backslash":   many(400) + "{\"msg\": \"unterminated\\\n" + compact(t, one),
		"after an unclosed quote, scanned with the Secret in one piece": "log:\n{\"msg\": \"unterminated\n{\"x\": \"y\"}\n" + one,
		// A nested value on a line of its own no deeper than the Secret's
		// opening brace: still inside it, after its key's colon or an item's comma.
		"with a nested object at the opening indent":                     "log:\n  {\n    \"apiVersion\": \"v1\",\n    \"kind\": \"Secret\",\n    \"metadata\":\n  {\n    \"name\": \"app-db\"\n  },\n    \"data\": {\"password\": \"" + base64.StdEncoding.EncodeToString([]byte(synthEveryA)) + "\"}\n  }\n",
		"after a value cut mid-line inside the data block":               cutValue,
		"past the cap, after a value cut mid-line inside the data block": many(400) + cutValue,
		"with a nested object at column 0":                               nested0,
		// Cut short at the end, so the retry fails too: its kind and data are
		// still read together.
		"cut short, with a nested object at the opening indent": "log:\n  {\n    \"apiVersion\": \"v1\",\n    \"kind\": \"Secret\",\n    \"data\":\n  {\n    \"password\": \"" + base64.StdEncoding.EncodeToString([]byte(synthEveryA)) + "\"",
		"cut short, with a nested object at column 0":           "log:\n{\n\"kind\": \"Secret\",\n\"data\":\n{\"password\": \"" + base64.StdEncoding.EncodeToString([]byte(synthEveryA)) + "\",\n\"other\":",
		// A retry that reads a broken line's object with the Secret after it:
		// the Secret's line is still tried on its own.
		"as a broken Secret's data, read by a retry":                                "log:\n{\"kind\": \"Secret\", \"data\":\n" + compact(t, one) + "\n}\n",
		"under a key a later one overwrites, read by a retry":                       "log:\n{\"x\":\n" + compact(t, one) + "\n, \"x\": 1}\n",
		"on the line after a value a retry read":                                    "log:\n{\"x\":\n{\"a\": 1}\n} " + compact(t, one) + "\n",
		"with a nested object at column 0, after two broken lines ending in commas": "log:\n{\"x\": oops,\n{\"y\": oops,\n" + nested0 + strings.Repeat("padding line\n", 2000),
		// A broken line ending in a key's colon, then a Secret on a line of its
		// own: the Secret is a value of its own, not that key's.
		"after a broken line ending in a data key's colon":       "log:\n{\"data\":\n" + one,
		"after a broken line ending in a stringData key's colon": "log:\n{\"x\": 1, \"stringData\":\n" + one,
		"after a broken line ending in a comma":                  "log:\n[{\"x\": oops},\n" + one,
		"in a List whose item starts at the list's indent":       "log:\n{\"kind\": \"List\", \"items\": [\n" + one + "\n]}\n",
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
	largeInput(t)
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
	largeInput(t)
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
	largeInput(t)
	var bad strings.Builder
	bad.WriteString("Secret listing\n")
	for i := 0; i < 20000; i++ {
		bad.WriteString("{ not json\n[1]\n")
	}
	bad.WriteString(strings.Repeat("[", 1<<20))
	for name, text := range map[string]string{
		"lines that decode to nothing, then one that never closes": bad.String(),
		// Each try's stretch ends at the next line; the decode stops there, cut
		// short, and its retry reads on to the end of the text: the retries
		// are bounded by the text's length in all.
		"values cut short at their stretch, the rest one long value": "Secret\n" + strings.Repeat("{\"k\": [\n", 250) + strings.Repeat("1,\n", 1<<20),
		// Values that decode, then a long tail: nothing reads ahead past a try.
		// The same, the long value broken at its end: each retry fails there, on a syntax error.
		"values cut short at their stretch, the rest one long broken value": "Secret\n" + strings.Repeat("{\"k\": [\n", 250) + strings.Repeat("1,\n", 1<<20) + "x",
		// The same with "Secret" at its end, so a retry that reads to the end scans to it.
		"values cut short at their stretch, the rest one long value ending in Secret": "Secret\n" + strings.Repeat("{\"k\": [\n", 250) + strings.Repeat("1,\n", 1<<20) + "\"Secret\"",
		"values that decode, then a long tail":                                        "Secret\n" + strings.Repeat("{},\n", 250) + strings.Repeat("x,\n", 1<<20),
	} {
		t.Run(name, func(t *testing.T) {
			// The whole path runs too; a quadratic read fails the package's
			// timeout. No wall-clock bound here: under -race on a loaded CI
			// runner these take longer than any bound that would catch a
			// regression, and the byte count below is the deterministic check.
			var s Seen
			s.CollectToolResult(stdoutResult(t, text))
			// What the retries' decoders take from the text is bounded by a
			// multiple of its length: twice past their stretches, once more
			// for the stretches themselves, and the decoder's buffering.
			// Unbounded, these take it once per try.
			c := toolResultCollector{set: &Seen{}}
			if got := c.embeddedJSON(text, 0); got > 8*len(text) {
				t.Errorf("the retries took %d bytes of a %d-byte text", got, len(text))
			}
		})
	}
}
