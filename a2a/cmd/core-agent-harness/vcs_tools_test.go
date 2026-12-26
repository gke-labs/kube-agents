package main

import (
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/go-steer/core-agent/v3/pkg/tools"
)

// The harness registers no core-agent vcs_* tool and loads no project config.
// core-agent builds its vcs_* suite only through pkg/compose
// (BuildVCSTools) or pkg/tools/vcs, from a config's vcs block; the harness
// builds its tools from an empty config.Config with the builtins a grant
// names, and its forge access goes through the broker's /v1/vcs/ routes.
// So core-agent's vcs behaviour (workspace trust on a project vcs config,
// forge token_file and token_env rules, vcs_clone's write gate, per-session
// working copies under vcs.workspace_dir; v3.3.2) never runs in a worker.
// A change that wires either package in must decide those deliberately.
func TestTheHarnessBuildsNoCoreAgentVCSTools(t *testing.T) {
	found, checked, err := vcsToolImports(".")
	if err != nil {
		t.Fatal(err)
	}
	if checked == 0 {
		t.Fatal("no harness source files read")
	}
	for _, f := range found {
		t.Errorf("%s: the harness would build core-agent's vcs_* tools", f)
	}
}

// The check itself finds either package, and a subpackage of it, in a file
// that imports it.
func TestTheVCSImportCheckFindsAnImport(t *testing.T) {
	for _, path := range []string{
		"github.com/go-steer/core-agent/v3/pkg/compose",
		"github.com/go-steer/core-agent/v3/pkg/tools/vcs",
		"github.com/go-steer/core-agent/v3/pkg/tools/vcs/forge",
	} {
		dir := t.TempDir()
		src := "package main\n\nimport _ \"" + path + "\"\n"
		if err := os.WriteFile(filepath.Join(dir, "x.go"), []byte(src), 0o600); err != nil {
			t.Fatal(err)
		}
		found, checked, err := vcsToolImports(dir)
		if err != nil || checked != 1 || len(found) != 1 {
			t.Errorf("%s: found %v, checked %d, err %v", path, found, checked, err)
		}
	}
}

// vcsToolImports lists the non-test Go files in dir that import core-agent's
// pkg/compose or pkg/tools/vcs, and how many files it read.
func vcsToolImports(dir string) ([]string, int, error) {
	refused := []string{
		"github.com/go-steer/core-agent/v3/pkg/compose",
		"github.com/go-steer/core-agent/v3/pkg/tools/vcs",
	}
	files, err := filepath.Glob(filepath.Join(dir, "*.go"))
	if err != nil {
		return nil, 0, err
	}
	fset := token.NewFileSet()
	var found []string
	checked := 0
	for _, name := range files {
		if strings.HasSuffix(name, "_test.go") {
			continue
		}
		f, err := parser.ParseFile(fset, name, nil, parser.ImportsOnly)
		if err != nil {
			return nil, checked, err
		}
		checked++
		for _, imp := range f.Imports {
			path, _ := strconv.Unquote(imp.Path.Value)
			for _, r := range refused {
				if path == r || strings.HasPrefix(path, r+"/") {
					found = append(found, filepath.Base(name)+" imports "+path)
				}
			}
		}
	}
	return found, checked, nil
}

// A worker grant names core-agent built-ins only, and none of them is a vcs_*
// tool, so no grant can switch the suite on through the harness's builtins.
func TestNoGrantableBuiltinIsAVCSTool(t *testing.T) {
	names := tools.BuiltinToolNames()
	if len(names) == 0 {
		t.Fatal("core-agent reports no built-in tools")
	}
	for _, name := range names {
		if strings.HasPrefix(name, "vcs_") {
			t.Errorf("core-agent built-in %q is a vcs tool: the harness's grants could now reach it", name)
		}
		var b tools.BuiltinTools
		if strings.HasPrefix(name, "vcs_") && enable(&b, name) == nil {
			t.Errorf("a grant of %q is accepted", name)
		}
	}
}
