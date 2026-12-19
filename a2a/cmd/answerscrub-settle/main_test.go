package main

import (
	"bytes"
	"go/parser"
	"go/token"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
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

// Over the cap, the command refuses and prints nothing on standard output.
func TestTheCommandRefusesAnInputOverItsCap(t *testing.T) {
	var out, errOut bytes.Buffer
	if code := run(strings.NewReader(strings.Repeat("a", maxInputBytes+1)), &out, &errOut); code != 2 || out.Len() != 0 {
		t.Fatalf("exit %d, %d bytes out; want 2 and nothing", code, out.Len())
	}
}

// The command is pure: it imports only what reads standard input and writes
// standard output, and the scrub. A package that reads a file, the
// environment or the network would have to be added here.
func TestTheCommandReadsOnlyStandardInput(t *testing.T) {
	f, err := parser.ParseFile(token.NewFileSet(), "main.go", nil, parser.ImportsOnly)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, imp := range f.Imports {
		path, _ := strconv.Unquote(imp.Path.Value)
		got = append(got, path)
	}
	slices.Sort(got)
	want := []string{"fmt", "github.com/gke-labs/kube-agents/a2a/lib/answerscrub", "io", "os"}
	if !slices.Equal(got, want) {
		t.Fatalf("imports %v, want exactly %v", got, want)
	}
	raw, err := os.ReadFile("main.go")
	if err != nil {
		t.Fatal(err)
	}
	body := string(raw)
	for _, call := range []string{"os.Open", "os.ReadFile", "os.Getenv", "os.LookupEnv", "os.Environ", "os.Create", "os.WriteFile"} {
		if strings.Contains(body, call) {
			t.Errorf("main.go calls %s", call)
		}
	}
}
