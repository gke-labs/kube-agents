package gateway

import (
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// routeAuthors.BuiltinScheduleRun is what resolveProfile reads to give a
// route a project target (#6667, row 4). Only the trigger ingress may set it,
// from the trigger the run's grant binds: a turn, a delegation or any other
// route that set it would resolve a project target. Read from the parsed
// source, not by text, so an assignment, a key in any literal, or an
// unkeyed literal that sets it by position are all found.
func TestOnlyTheTriggerIngressSetsBuiltinScheduleRun(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	var refs, unkeyed []string
	for _, name := range files {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		src, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		file, err := parser.ParseFile(fset, name, src, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(file, func(n ast.Node) bool {
			switch n := n.(type) {
			case *ast.SelectorExpr:
				if n.Sel.Name == "BuiltinScheduleRun" {
					refs = append(refs, name+": read or assigned")
				}
			case *ast.KeyValueExpr:
				if id, ok := n.Key.(*ast.Ident); ok && id.Name == "BuiltinScheduleRun" {
					refs = append(refs, name+": keyed")
				}
			case *ast.CompositeLit:
				if id, ok := n.Type.(*ast.Ident); ok && id.Name == "routeAuthors" {
					for _, elt := range n.Elts {
						if _, ok := elt.(*ast.KeyValueExpr); !ok {
							unkeyed = append(unkeyed, fset.Position(n.Pos()).String())
							break
						}
					}
				}
			}
			return true
		})
	}
	sort.Strings(refs)
	want := []string{"profiles.go: read or assigned", "trigger_ingress.go: keyed"}
	if strings.Join(refs, "\n") != strings.Join(want, "\n") {
		t.Errorf("BuiltinScheduleRun is used at %q, want only resolveProfile's read and the trigger ingress's keyed setter %q", refs, want)
	}
	if len(unkeyed) != 0 {
		t.Errorf("unkeyed routeAuthors literals at %v can set BuiltinScheduleRun by position without naming it", unkeyed)
	}
}
