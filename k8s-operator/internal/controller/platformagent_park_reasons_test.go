/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// parkReasonValues is every reason a park write may name, as the call site
// spells it, with its value. A park write naming anything not here fails
// TestEveryParkWriteUsesAParkedReason: add the constant here and its value to
// agentv1alpha1's park reasons, which the MCP bridge's copy is checked
// against, so the bridge stops listing an agent parked for the new reason.
var parkReasonValues = map[string]string{
	"reasonAnotherPlatformAgent":                   reasonAnotherPlatformAgent,
	"reasonAnotherPlatformAgentInCluster":          reasonAnotherPlatformAgentInCluster,
	"agentv1alpha1.PlatformAgentParkedInNamespace": agentv1alpha1.PlatformAgentParkedInNamespace,
	"agentv1alpha1.PlatformAgentParkedInCluster":   agentv1alpha1.PlatformAgentParkedInCluster,
}

// parkFunc matches the name of a function whose Ready writes are park writes
// wherever it is declared.
var parkFunc = regexp.MustCompile(`(?i)park`)

// parkWrite is one updateStatusDegraded call the scan counts as a park write.
type parkWrite struct {
	where  string // file:line
	reason string // the reason argument as written, or "<expr>"
}

// parkWrites reads the package's non-test sources in dir and returns its park
// writes: each updateStatusDegraded call that is in a platformagent_park*.go
// file, or in a function whose name matches parkFunc, or that passes a reason
// parkReasonValues names. The package's other updateStatusDegraded calls write
// refusal reasons (a reserved service account name, a missing RuntimeClass and
// the like), which the MCP bridge does not treat as parked, and are not
// returned.
func parkWrites(t *testing.T, dir string) []parkWrite {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(dir, "*.go"))
	if err != nil {
		t.Fatal(err)
	}
	var writes []parkWrite
	fset := token.NewFileSet()
	for _, path := range files {
		if strings.HasSuffix(path, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, path, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		parkFile := strings.HasPrefix(filepath.Base(path), "platformagent_park")
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Body == nil {
				continue
			}
			inPark := parkFile || parkFunc.MatchString(fn.Name.Name)
			ast.Inspect(fn.Body, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				sel, ok := call.Fun.(*ast.SelectorExpr)
				if !ok || sel.Sel.Name != "updateStatusDegraded" || len(call.Args) < 3 {
					return true
				}
				reason := reasonExpr(call.Args[2])
				if _, known := parkReasonValues[reason]; inPark || known {
					pos := fset.Position(call.Pos())
					writes = append(writes, parkWrite{fmt.Sprintf("%s:%d", filepath.Base(pos.Filename), pos.Line), reason})
				}
				return true
			})
		}
	}
	return writes
}

// reasonExpr spells a reason argument as parkReasonValues keys it: an
// identifier, or package.Name; anything else is "<expr>".
func reasonExpr(e ast.Expr) string {
	switch e := e.(type) {
	case *ast.Ident:
		return e.Name
	case *ast.SelectorExpr:
		if x, ok := e.X.(*ast.Ident); ok {
			return x.Name + "." + e.Sel.Name
		}
	}
	return "<expr>"
}

// TestEveryParkWriteUsesAParkedReason: each reason the operator writes to
// Ready when it parks an agent is one of agentv1alpha1's park reasons, the
// list the MCP bridge's copy must match (#10840), and each reason on that list
// is written by some park write. A park reason that reached the status without
// the list would leave the bridge listing the parked agent as a deployment; a
// listed reason no park write uses could later be reused for something else
// and hide those agents from the bridge.
func TestEveryParkWriteUsesAParkedReason(t *testing.T) {
	writes := parkWrites(t, ".")
	listed := agentv1alpha1.PlatformAgentParkedReasons()
	if len(writes) < len(listed) {
		t.Fatalf("found %d park writes (%v), want at least %d: did updateStatusDegraded or the park code move?", len(writes), writes, len(listed))
	}
	written := map[string]bool{}
	for _, w := range writes {
		value, ok := parkReasonValues[w.reason]
		if !ok {
			t.Errorf("%s: a park write passes %s as Ready's reason; pass a park reason constant, and for a new one add it to parkReasonValues and its value to agentv1alpha1's park reasons", w.where, w.reason)
			continue
		}
		if !slices.Contains(listed, value) {
			t.Errorf("%s: a park write passes %s (%q), which agentv1alpha1.PlatformAgentParkedReasons() does not list", w.where, w.reason, value)
		}
		written[value] = true
	}
	for _, value := range listed {
		if !written[value] {
			t.Errorf("agentv1alpha1.PlatformAgentParkedReasons() lists %q, which no park write passes; remove it there and from the MCP bridge's parkedReasons", value)
		}
	}
}

// TestParkWritesSeesEveryPark: the scan above counts a write in a park file, a
// write in a park function elsewhere, and a write elsewhere that passes a park
// reason, spelling each reason as written; it skips other writes and tests.
func TestParkWritesSeesEveryPark(t *testing.T) {
	dir := t.TempDir()
	park := `package controller

func (r *R) anything() {
	_ = r.updateStatusDegraded(ctx, agent, reasonNewPark, msg, false)
	_ = r.updateStatusDegraded(ctx, agent, "Literal", msg, false)
	_ = r.other(ctx, agent, reasonIgnored)
}
`
	other := `package controller

func (r *R) quarantinePark() {
	_ = r.updateStatusDegraded(ctx, agent, reasonQuarantine, msg, false)
}

func (r *R) refuse() {
	_ = r.updateStatusDegraded(ctx, agent, reasonRefused, msg, false)
	_ = r.updateStatusDegraded(ctx, agent, agentv1alpha1.PlatformAgentParkedInCluster, msg, false)
}
`
	for name, src := range map[string]string{
		"platformagent_park_new.go":      park,
		"platformagent_park_new_test.go": strings.Replace(park, "reasonNewPark", "reasonInATest", 1),
		"platformagent_other.go":         other,
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(src), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	var got []string
	for _, w := range parkWrites(t, dir) {
		got = append(got, w.where+" "+w.reason)
	}
	want := []string{
		"platformagent_other.go:4 reasonQuarantine",
		"platformagent_other.go:9 agentv1alpha1.PlatformAgentParkedInCluster",
		"platformagent_park_new.go:4 reasonNewPark",
		"platformagent_park_new.go:5 <expr>",
	}
	if !slices.Equal(got, want) {
		t.Fatalf("parkWrites = %q, want %q", got, want)
	}
}
