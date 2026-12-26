package main

import (
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/go-steer/core-agent/v3/pkg/tools"
)

// The harness links none of core-agent's vcs_* suite. core-agent builds that
// suite only through pkg/compose (BuildVCSTools) or pkg/tools/vcs, from a
// config's vcs block; the harness builds its tools from an empty config.Config
// with the builtins a grant names, and a worker's forge access goes through
// the credential broker. So core-agent's vcs behaviour (workspace trust on a
// project vcs config, forge token_file and token_env rules, vcs_clone's write
// gate, per-session working copies under vcs.workspace_dir; v3.3.2) never runs
// in a worker. A change that links either package in, directly or through a
// package the harness imports, must decide those deliberately.
// (TestTheHarnessCallsNoDiscovery refuses a direct pkg/compose import; this
// reads the whole dependency graph.)
func TestTheHarnessLinksNoCoreAgentVCSSuite(t *testing.T) {
	goTool := filepath.Join(runtime.GOROOT(), "bin", "go")
	out, err := exec.Command(goTool, "list", "-deps", "-f", "{{.ImportPath}}", ".").Output()
	if err != nil {
		t.Fatalf("go list -deps: %v", err)
	}
	deps := strings.Fields(string(out))
	if len(deps) == 0 {
		t.Fatal("go list -deps listed nothing")
	}
	sawCoreAgent := false
	for _, dep := range deps {
		if strings.HasPrefix(dep, coreAgentModule+"/") {
			sawCoreAgent = true
		}
		if isCoreAgentVCSSuite(dep) {
			t.Errorf("the harness links %s: it would build core-agent's vcs_* tools", dep)
		}
	}
	if !sawCoreAgent {
		t.Fatal("no core-agent package among the harness's dependencies: the check read the wrong graph")
	}
}

const coreAgentModule = "github.com/go-steer/core-agent/v3"

// isCoreAgentVCSSuite reports whether an import path is core-agent's
// pkg/compose or pkg/tools/vcs, or a package under either.
func isCoreAgentVCSSuite(path string) bool {
	for _, p := range []string{coreAgentModule + "/pkg/compose", coreAgentModule + "/pkg/tools/vcs"} {
		if path == p || strings.HasPrefix(path, p+"/") {
			return true
		}
	}
	return false
}

func TestTheVCSSuiteMatchIsExact(t *testing.T) {
	for path, want := range map[string]bool{
		coreAgentModule + "/pkg/compose":         true,
		coreAgentModule + "/pkg/tools/vcs":       true,
		coreAgentModule + "/pkg/tools/vcs/forge": true,
		coreAgentModule + "/pkg/tools":           false,
		coreAgentModule + "/pkg/tools/vcsx":      false,
		coreAgentModule + "/pkg/composer":        false,
		"example.com/other/pkg/compose":          false,
	} {
		if got := isCoreAgentVCSSuite(path); got != want {
			t.Errorf("isCoreAgentVCSSuite(%q) = %v, want %v", path, got, want)
		}
	}
}

// A worker grant names a core-agent built-in, and the harness refuses every
// vcs_* name: none is a built-in, and enable turns on only built-ins.
func TestAGrantCannotNameAVCSTool(t *testing.T) {
	for _, name := range tools.BuiltinToolNames() {
		if strings.HasPrefix(name, "vcs_") {
			t.Errorf("core-agent built-in %q is a vcs tool: a grant could now reach it", name)
		}
	}
	for _, name := range []string{
		"vcs_capabilities", "vcs_clone", "vcs_status", "vcs_diff", "vcs_log",
		"vcs_commit", "vcs_publish", "vcs_propose", "vcs_proposal_view",
		"vcs_proposal_list", "vcs_proposal_comment",
	} {
		var b tools.BuiltinTools
		if err := enable(&b, name); err == nil {
			t.Errorf("a grant of %q is accepted", name)
		}
	}
}
