package main

import (
	"bytes"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"math/rand/v2"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// The command settles what it reads and writes only that: a text the chain
// changes comes out as the chain leaves it, and a second run changes nothing.
func TestTheCommandPrintsTheSettledText(t *testing.T) {
	for _, in := range []string{
		"",
		"the pod was ready",
		`{"kind":"fleet-audit-findings-record","clusters":[{"name":"prod"}]}`,
		"token=[redacted]]a1B2c3D4e5F6g7H8",
		"password=Zq81mXv0Lw2Rt7Yp",
	} {
		var out, errOut bytes.Buffer
		if code := run(strings.NewReader(in), &out, &errOut); code != 0 {
			t.Fatalf("%q: exit %d, %s", in, code, errOut.String())
		}
		if out.String() != chain(in) {
			t.Errorf("%q: printed %q, want %q", in, out.String(), chain(in))
		}
		var again bytes.Buffer
		if code := run(strings.NewReader(out.String()), &again, &errOut); code != 0 || again.String() != out.String() {
			t.Errorf("%q: a second run changed %q to %q (exit %d)", in, out.String(), again.String(), code)
		}
	}
	var out, errOut bytes.Buffer
	if code := run(strings.NewReader("password=Zq81mXv0Lw2Rt7Yp"), &out, &errOut); code != 0 || strings.Contains(out.String(), "Zq81mXv0Lw2Rt7Yp") {
		t.Errorf("a credential value came through: %q", out.String())
	}
}

// A text that takes more rounds than the step's bound is one the chain still
// changes: the command exits 3 and prints nothing, so no seal covers it.
func TestTheCommandRefusesATextThatDoesNotSettle(t *testing.T) {
	keys := []string{"token", "secret", "auth", "password", "api_key"}
	var b strings.Builder
	b.WriteString("password: [redacted]]Zq11aaBB7x")
	for i := range 12 {
		b.WriteString("`" + keys[i%len(keys)] + "`: Zq" + strconv.Itoa(10+i) + "aB7x]Zq" + strconv.Itoa(10+i) + "cD7x")
	}
	var out, errOut bytes.Buffer
	if code := run(strings.NewReader(b.String()), &out, &errOut); code != 3 || out.Len() != 0 {
		t.Fatalf("exit %d, %d bytes out; want 3 and nothing", code, out.Len())
	}
}

// Over the cap, the command refuses and prints nothing on standard output.
func TestTheCommandRefusesAnInputOverItsCap(t *testing.T) {
	var out, errOut bytes.Buffer
	if code := run(strings.NewReader(strings.Repeat("a", maxInputBytes+1)), &out, &errOut); code != 2 || out.Len() != 0 {
		t.Fatalf("exit %d, %d bytes out; want 2 and nothing", code, out.Len())
	}
}

// The command is pure: it imports only what reads standard input and writes
// standard output, and the scrub, and of package os it uses Stdin, Stdout,
// Stderr and Exit alone, whatever name it imports it under. A read of a file,
// the environment or the network would have to change this test.
func TestTheCommandReadsOnlyStandardInput(t *testing.T) {
	f, err := parser.ParseFile(token.NewFileSet(), "main.go", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	osName := ""
	for _, imp := range f.Imports {
		path, _ := strconv.Unquote(imp.Path.Value)
		got = append(got, path)
		if path == "os" {
			osName = "os"
			if imp.Name != nil {
				osName = imp.Name.Name
			}
		}
	}
	slices.Sort(got)
	want := []string{"fmt", "github.com/gke-labs/kube-agents/a2a/lib/answerscrub", "io", "os"}
	if !slices.Equal(got, want) {
		t.Fatalf("imports %v, want exactly %v", got, want)
	}
	allowed := map[string]bool{"Stdin": true, "Stdout": true, "Stderr": true, "Exit": true}
	ast.Inspect(f, func(n ast.Node) bool {
		sel, ok := n.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		if id, ok := sel.X.(*ast.Ident); ok && id.Name == osName && !allowed[sel.Sel.Name] {
			t.Errorf("main.go uses %s.%s", osName, sel.Sel.Name)
		}
		return true
	})
}

// A seal-shaped corpus: findings-record lines whose string fields carry
// synthetic text of the shapes the scrub reads (key-value pairs, header
// lines, JSON in a string, markers with a run glued onto a "]"). The command
// settles each within its bound, and its output is one the chain leaves
// unchanged: the CI guard for the seal (#9847). A settled line that is no
// longer JSON is one the seal refuses (the cluster is sealed as skipped);
// those stay rare. A change to the scrub's rules that breaks either fails
// here.
func TestTheCommandSettlesSealShapedRecords(t *testing.T) {
	r := rand.New(rand.NewPCG(9847, 24))
	const alnum = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
	tok := func() string {
		b := make([]byte, 10+r.IntN(18))
		for i := range b {
			b[i] = alnum[r.IntN(len(alnum))]
		}
		return string(b)
	}
	pick := func(xs ...string) string { return xs[r.IntN(len(xs))] }
	text := func() string {
		var b strings.Builder
		for k := 1 + r.IntN(4); k > 0; k-- {
			b.WriteString(pick(
				"kubectl get pods -n payments -o json",
				pick("token", "password", "secret", "name", "mode")+"="+tok(),
				"Authorization: Bearer "+tok(),
				`{"`+pick("token", "path")+`":"`+tok()+`"}`,
				"[redacted]]"+tok(),
				"`"+pick("auth", "secret", "name")+"`: "+tok(),
				pick("auth", "path")+" -> "+tok(),
				"the deployment has 3 replicas",
			))
			b.WriteString(pick(" ", "\n", ", ", "&"))
		}
		return b.String()
	}
	unsettled, changed, notJSON := 0, 0, 0
	for i := range 1500 {
		rec := map[string]any{
			"kind": "fleet-audit-findings-record", "version": 1, "audit": "compliance-audit",
			"clusters": []any{map[string]any{"name": "acme/us-east1/c" + strconv.Itoa(i), "checks_run": []any{map[string]any{"check": "c", "command": text()}}}},
			"findings": []any{map[string]any{"excerpt": text(), "impact": text(), "title": text()}},
			"skipped":  []any{}, "declared": []any{}, "resolved_because": []any{}, "declared_intent_searched": []any{},
		}
		raw, err := json.Marshal(rec)
		if err != nil {
			t.Fatal(err)
		}
		line := "FLEET_AUDIT_RECORD " + string(raw)
		var out, errOut bytes.Buffer
		code := run(strings.NewReader(line), &out, &errOut)
		if code == 3 {
			unsettled++
			continue
		}
		if code != 0 {
			t.Fatalf("record %d: exit %d, %s", i, code, errOut.String())
		}
		if out.String() != line {
			changed++
		}
		for name, other := range map[string]func(string) string{
			"the chain": chain,
			"an executor's": func(x string) string {
				return answerscrub.ScrubMarkerBracketRuns(answerscrub.ScrubKeySeparatorForms(answerscrub.Scrub(x, nil)))
			},
			"the bracket step after ScrubInline alone": func(x string) string { return answerscrub.ScrubMarkerBracketRuns(answerscrub.ScrubInline(x)) },
		} {
			if other(out.String()) != out.String() {
				t.Errorf("record %d: %s changes the command's output", i, name)
			}
		}
		if !json.Valid([]byte(strings.TrimPrefix(out.String(), "FLEET_AUDIT_RECORD "))) {
			notJSON++
		}
	}
	t.Logf("%d of 1500 records changed; %d did not settle; %d settled to a line that is not JSON", changed, unsettled, notJSON)
	if notJSON > 15 {
		t.Errorf("%d of 1500 settled lines are not JSON, more than 1%%: the seal would refuse them", notJSON)
	}
	if unsettled != 0 {
		t.Errorf("%d records did not settle within the bound", unsettled)
	}
	if changed < 500 {
		t.Errorf("only %d of 1500 records changed: the corpus no longer reaches the scrub", changed)
	}
}
