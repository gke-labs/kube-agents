package main

import (
	"go/ast"
	"go/parser"
	"go/token"
	"go/types"
	"strings"
	"testing"
)

// The subcommand refuses to start without the bus, with an unusable lifetime
// ceiling, or without its token, rather than serving answers it cannot back.
func TestSessionRevocationsRefusesAnIncompleteEnvironment(t *testing.T) {
	t.Setenv("NATS_URL", "")
	if err := run([]string{"session-revocations"}); err == nil || !strings.Contains(err.Error(), "NATS_URL") {
		t.Fatalf("no NATS_URL: %v", err)
	}
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	t.Setenv("A2A_TASK_CREDENTIAL_MAX_LIFETIME", "forever")
	if err := run([]string{"session-revocations"}); err == nil || !strings.Contains(err.Error(), "A2A_TASK_CREDENTIAL_MAX_LIFETIME") {
		t.Fatalf("bad ceiling: %v", err)
	}
	t.Setenv("A2A_TASK_CREDENTIAL_MAX_LIFETIME", "")
	t.Setenv("A2A_BUS_TOKEN_FILE", t.TempDir()+"/missing")
	if err := run([]string{"session-revocations"}); err == nil || !strings.Contains(err.Error(), "bus token") {
		t.Fatalf("no token: %v", err)
	}
	if err := run([]string{"session-revocations", "extra"}); err == nil {
		t.Fatal("an extra argument was accepted")
	}
}

// The revocation process dials with the inbox owner the operator names
// (sessionrevoke.InboxOwner, from A2A_BUS_USER), not a fixed name: the
// identity's user changed in gke-labs/kube-agents#9149, and the prefix
// follows the operator's map.
func TestSessionRevocationsDialsWithTheOperatorsInboxOwner(t *testing.T) {
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "session_revocations.go", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	var owners []string
	ast.Inspect(file, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		if sel, ok := call.Fun.(*ast.SelectorExpr); ok && sel.Sel.Name == "KSATokenNATSOptions" && len(call.Args) == 2 {
			owners = append(owners, types.ExprString(call.Args[1]))
		}
		return true
	})
	if len(owners) != 1 || owners[0] != "sessionrevoke.InboxOwner()" {
		t.Fatalf("the bus dial's inbox owners are %q, want one, sessionrevoke.InboxOwner()", owners)
	}
}

// Both subjects off is refused before anything else is read.
func TestSessionRevocationsRefusesNoSubject(t *testing.T) {
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	if err := run([]string{"session-revocations", "-session=false"}); err == nil || !strings.Contains(err.Error(), "both off") {
		t.Fatalf("neither subject: %v", err)
	}
	if err := run([]string{"session-revocations", "-session=false", "-task", "-socket"}); err == nil {
		t.Fatal("a flag missing its value was accepted")
	}
}
