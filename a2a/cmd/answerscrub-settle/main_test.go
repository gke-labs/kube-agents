package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"math/rand/v2"
	"path/filepath"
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

// The command is pure: across every non-test file of its package, it imports
// only what reads standard input and writes standard output, and the scrub, and
// of package os it uses Stdin, Stdout, Stderr and Exit alone, whatever name it
// imports it under. A dot-import of any package is refused, since its calls
// would read as bare names. A read of a file, the environment or the network
// would have to change this test.
func TestTheCommandReadsOnlyStandardInput(t *testing.T) {
	names, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	files := map[string]*ast.File{}
	for _, name := range names {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		f, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		files[name] = f
	}
	if _, ok := files["main.go"]; !ok {
		t.Fatal("no main.go in the package")
	}
	for _, problem := range purityProblems(files) {
		t.Error(problem)
	}
}

// pureImports are the imports the command's package may hold, across its files.
var pureImports = []string{"fmt", "github.com/gke-labs/kube-agents/a2a/lib/answerscrub", "io", "os"}

// purityProblems is what makes files, a package's non-test sources by name, not
// pure: imports other than pureImports, a dot-import, or a use of package os
// beyond Stdin, Stdout, Stderr and Exit.
func purityProblems(files map[string]*ast.File) []string {
	var problems []string
	seen := map[string]bool{}
	allowed := map[string]bool{"Stdin": true, "Stdout": true, "Stderr": true, "Exit": true}
	names := make([]string, 0, len(files))
	for name := range files {
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		f := files[name]
		osName := ""
		for _, imp := range f.Imports {
			path, _ := strconv.Unquote(imp.Path.Value)
			seen[path] = true
			if !slices.Contains(pureImports, path) {
				problems = append(problems, fmt.Sprintf("%s imports %s", name, path))
			}
			if imp.Name != nil && imp.Name.Name == "." {
				problems = append(problems, fmt.Sprintf("%s dot-imports %s", name, path))
			}
			if path == "os" {
				osName = "os"
				if imp.Name != nil {
					osName = imp.Name.Name
				}
			}
		}
		ast.Inspect(f, func(n ast.Node) bool {
			sel, ok := n.(*ast.SelectorExpr)
			if !ok {
				return true
			}
			if id, ok := sel.X.(*ast.Ident); ok && osName != "" && id.Name == osName && !allowed[sel.Sel.Name] {
				problems = append(problems, fmt.Sprintf("%s uses %s.%s", name, osName, sel.Sel.Name))
			}
			return true
		})
	}
	for _, path := range pureImports {
		if !seen[path] {
			problems = append(problems, fmt.Sprintf("the package no longer imports %s", path))
		}
	}
	return problems
}

// The purity check catches a second source file that reads the environment
// or the network, and a dot-import of os, which the first version missed.
func TestThePurityCheckCatchesASecondFileAndADotImport(t *testing.T) {
	parse := func(src string) *ast.File {
		t.Helper()
		f, err := parser.ParseFile(token.NewFileSet(), "x.go", src, 0)
		if err != nil {
			t.Fatal(err)
		}
		return f
	}
	main := parse("package main\nimport (\n\"fmt\"\n\"io\"\n\"os\"\n\"github.com/gke-labs/kube-agents/a2a/lib/answerscrub\"\n)\nvar _ = fmt.Sprint\nvar _ io.Reader\nvar _ = answerscrub.Redacted\nfunc main() { os.Exit(0) }\n")
	if got := purityProblems(map[string]*ast.File{"main.go": main}); len(got) != 0 {
		t.Fatalf("a pure package: %v", got)
	}
	second := parse("package main\nimport (\n\"net/http\"\n\"os\"\n)\nvar _ = http.Get\nvar _ = os.Getenv\n")
	if got := purityProblems(map[string]*ast.File{"main.go": main, "extra.go": second}); len(got) != 2 {
		t.Fatalf("a second file importing net/http and reading the environment: %v, want two problems", got)
	}
	dot := parse("package main\nimport (\n\"fmt\"\n\"io\"\n. \"os\"\n\"github.com/gke-labs/kube-agents/a2a/lib/answerscrub\"\n)\nvar _ = fmt.Sprint\nvar _ io.Reader\nvar _ = answerscrub.Redacted\nfunc main() { _ = Getenv(\"x\") }\n")
	if got := purityProblems(map[string]*ast.File{"main.go": dot}); len(got) == 0 || !strings.Contains(strings.Join(got, ";"), "dot-imports os") {
		t.Fatalf("a dot-import of os: %v", got)
	}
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
