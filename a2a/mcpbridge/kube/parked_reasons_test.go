package kube

import (
	"go/ast"
	"go/parser"
	"go/token"
	"slices"
	"sort"
	"strconv"
	"testing"
)

// operatorParkReasonsFile holds the operator's
// agentv1alpha1.platformAgentParkedReasons, which this module cannot import.
const operatorParkReasonsFile = "../../../k8s-operator/api/v1alpha1/platformagent_park_reasons.go"

// operatorParkedReasons parses path and returns the values of the
// platformAgentParkedReasons slice, resolving each entry as a string literal
// or the name of a string constant declared in the same file.
func operatorParkedReasons(t *testing.T, path string) []string {
	t.Helper()
	file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
	if err != nil {
		t.Fatalf("parse %s: %v", path, err)
	}
	consts := map[string]string{}
	var list *ast.CompositeLit
	for _, decl := range file.Decls {
		gen, ok := decl.(*ast.GenDecl)
		if !ok {
			continue
		}
		for _, spec := range gen.Specs {
			vs, ok := spec.(*ast.ValueSpec)
			if !ok {
				continue
			}
			for i, name := range vs.Names {
				if i >= len(vs.Values) {
					continue
				}
				switch {
				case gen.Tok == token.CONST:
					if lit, ok := vs.Values[i].(*ast.BasicLit); ok && lit.Kind == token.STRING {
						v, err := strconv.Unquote(lit.Value)
						if err != nil {
							t.Fatalf("%s: const %s: %v", path, name.Name, err)
						}
						consts[name.Name] = v
					}
				case gen.Tok == token.VAR && name.Name == "platformAgentParkedReasons":
					cl, ok := vs.Values[i].(*ast.CompositeLit)
					if !ok {
						t.Fatalf("%s: platformAgentParkedReasons is not a slice literal", path)
					}
					list = cl
				}
			}
		}
	}
	if list == nil {
		t.Fatalf("%s declares no platformAgentParkedReasons; did it move? Update operatorParkReasonsFile and parkedReasons' comment in discovery.go", path)
	}
	var reasons []string
	for _, elt := range list.Elts {
		switch e := elt.(type) {
		case *ast.BasicLit:
			v, err := strconv.Unquote(e.Value)
			if err != nil || e.Kind != token.STRING {
				t.Fatalf("%s: platformAgentParkedReasons entry %s is not a string", path, e.Value)
			}
			reasons = append(reasons, v)
		case *ast.Ident:
			v, ok := consts[e.Name]
			if !ok {
				t.Fatalf("%s: platformAgentParkedReasons entry %s is not a string constant declared in that file", path, e.Name)
			}
			reasons = append(reasons, v)
		default:
			t.Fatalf("%s: platformAgentParkedReasons has an entry this test cannot resolve; keep entries as const names from that file or string literals", path)
		}
	}
	return reasons
}

// TestParkedReasonsMatchTheOperators: parkedReasons (discovery.go) lists
// exactly the operator's platformAgentParkedReasons (#10840). A park reason
// the operator adds alone would otherwise leave the bridge listing the parked
// agent as a deployment.
func TestParkedReasonsMatchTheOperators(t *testing.T) {
	want := operatorParkedReasons(t, operatorParkReasonsFile)
	sort.Strings(want)
	var got []string
	for r := range parkedReasons {
		got = append(got, r)
	}
	sort.Strings(got)
	if len(want) == 0 {
		t.Fatalf("%s: platformAgentParkedReasons is empty", operatorParkReasonsFile)
	}
	if !slices.Equal(got, want) {
		t.Fatalf("parkedReasons in a2a/mcpbridge/kube/discovery.go = %q, but platformAgentParkedReasons in k8s-operator/api/v1alpha1/platformagent_park_reasons.go = %q; make them match", got, want)
	}
}
