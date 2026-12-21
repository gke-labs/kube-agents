package sessionrevoke

import (
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The inbox owner is the operator's A2A_BUS_USER when it is one subject
// token, and BusUser otherwise.
func TestTheInboxOwnerIsTheOperatorsBusUserOrTheFallback(t *testing.T) {
	for _, c := range []struct{ env, want string }{
		{"broker", "broker"},
		{" broker ", "broker"},
		// A name other than the fallback, so the env is what is read.
		{"another-user", "another-user"},
		{"", BusUser},
		{"   ", BusUser},
		{"a.b", BusUser},
		{"a>", BusUser},
		{"a*", BusUser},
	} {
		t.Setenv(lib.EnvBusUser, c.env)
		if got := InboxOwner(); got != c.want {
			t.Errorf("A2A_BUS_USER %q: inbox owner %q, want %q", c.env, got, c.want)
		}
	}
	if err := os.Unsetenv(lib.EnvBusUser); err != nil {
		t.Fatal(err)
	}
	if got := InboxOwner(); got != BusUser {
		t.Errorf("A2A_BUS_USER unset: inbox owner %q, want %q", got, BusUser)
	}
	// The fallback is the operator's broker identity's user
	// (a2aBrokerBusUser), so a broker with no A2A_BUS_USER dials with the
	// prefix the map grants.
	if BusUser != "broker" {
		t.Errorf("BusUser = %q, want the broker identity's user %q", BusUser, "broker")
	}
}

// brokerIdentitySources are the files that dial the bus as the broker's
// identity: this package's and the a2a command that runs it.
var brokerIdentitySources = []string{".", "../cmd/a2a/session_revocations.go"}

// inboxRequestCalls are the nats.go calls that wait on a reply in the
// connection's inbox, and so subscribe under its prefix, or that make a
// subject under that prefix (NewInbox, NewRespInbox).
var inboxRequestCalls = map[string]bool{
	"Request": true, "RequestMsg": true, "RequestWithContext": true, "RequestMsgWithContext": true,
	"NewRespInbox": true, "NewInbox": true, "OldRequest": true,
}

// Nothing on the broker's identity waits on a reply in its inbox. The
// identity subscribes to no inbox (its grants name none), so such a call
// would fail under any name. And the inbox prefix is the one thing an inbox
// owner from the other side of the rename (gke-labs/kube-agents#9149) gets
// wrong. Asks name a reply subject of their own (lib.ScheduleReplySubject)
// and publish with PublishRequest. A selector call by one of these names, on
// any receiver, fails here.
func TestTheBrokerIdentityMakesNoInboxRequest(t *testing.T) {
	var files []string
	for _, src := range brokerIdentitySources {
		info, err := os.Stat(src)
		if err != nil {
			t.Fatal(err)
		}
		if !info.IsDir() {
			files = append(files, src)
			continue
		}
		matches, err := filepath.Glob(filepath.Join(src, "*.go"))
		if err != nil {
			t.Fatal(err)
		}
		for _, f := range matches {
			if !strings.HasSuffix(f, "_test.go") {
				files = append(files, f)
			}
		}
	}
	if len(files) < 2 {
		t.Fatalf("found %d source files, want this package's and the command's", len(files))
	}
	fset := token.NewFileSet()
	for _, f := range files {
		file, err := parser.ParseFile(fset, f, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(file, func(n ast.Node) bool {
			call, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			if sel, ok := call.Fun.(*ast.SelectorExpr); ok && inboxRequestCalls[sel.Sel.Name] {
				t.Errorf("%s: %s waits on a reply in the broker identity's inbox; name a reply subject and use PublishRequest", fset.Position(call.Pos()), sel.Sel.Name)
			}
			return true
		})
	}
}
