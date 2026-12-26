package main

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"testing"

	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/genai"

	"github.com/go-steer/core-agent/v3/pkg/permissions"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// TestAFailedReadFileResultCarriesItsErrorClass: a turn's read_file calls,
// run by core-agent's own tool, each get a result, and a failed one carries
// why it failed as the harness read it from the tool's error: a path that
// doesn't exist is missing, an unreadable file refused, and a path outside
// the workspace other (core-agent's scope denial wraps no sentinel). A read
// that works carries no class, and neither does a failed call of another
// tool.
func TestAFailedReadFileResultCarriesItsErrorClass(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "present.txt"), []byte("hi"), 0o600); err != nil {
		t.Fatal(err)
	}
	locked := filepath.Join(dir, "locked.txt")
	if err := os.WriteFile(locked, []byte("x"), 0o000); err != nil {
		t.Fatal(err)
	}
	outside := filepath.Join(t.TempDir(), "elsewhere.txt")
	if err := os.WriteFile(outside, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	want := map[string]string{
		"missing": coreagentwire.ErrorClassMissing,
		"present": "",
		"outside": coreagentwire.ErrorClassOther,
		"shell":   "",
	}
	calls := []*genai.FunctionCall{
		{ID: "missing", Name: "read_file", Args: map[string]any{"path": filepath.Join(dir, "absent.txt")}},
		{ID: "present", Name: "read_file", Args: map[string]any{"path": filepath.Join(dir, "present.txt")}},
		{ID: "outside", Name: "read_file", Args: map[string]any{"path": outside}},
		// Refused by the policy: the grant's shell is true alone.
		{ID: "shell", Name: "bash", Args: map[string]any{"command": "echo hi"}},
	}
	// Root reads a mode-000 file anyway.
	if os.Geteuid() != 0 {
		calls = append(calls, &genai.FunctionCall{ID: "locked", Name: "read_file", Args: map[string]any{"path": locked}})
		want["locked"] = coreagentwire.ErrorClassRefused
	}
	f := &fakeLLM{calls: calls}
	prev := newModel
	newModel = func(context.Context, string, bool) (adkmodel.LLM, error) { return f, nil }
	t.Cleanup(func() { newModel = prev })

	evs := runTurn(t, dir, coreagentwire.Envelope{Message: "read the files", Policy: coreagentwire.Policy{
		Tools: []string{"read_file", "bash"},
		Allow: []string{"read_file:*", "bash:true"},
	}})

	got := map[string]coreagentwire.Event{}
	for _, ev := range evs {
		if ev.Type == coreagentwire.TypeToolResult {
			got[ev.ID] = ev
		}
	}
	for id, class := range want {
		ev, ok := got[id]
		if !ok {
			t.Errorf("%s: no tool result in %+v", id, evs)
			continue
		}
		if ev.ErrorClass != class {
			t.Errorf("%s: result %+v has error class %q, want %q", id, ev, ev.ErrorClass, class)
		}
		if failed := class != "" || id == "shell"; ev.Failed != failed {
			t.Errorf("%s: result %+v failed=%v, want %v", id, ev, ev.Failed, failed)
		}
	}
}

// TestReadErrorClassReadsTheChainNotTheText: the class comes from the
// error's chain, wrapped as core-agent's read_file and gate wrap it. A text
// that only reads like a refusal is other.
func TestReadErrorClassReadsTheChainNotTheText(t *testing.T) {
	refusal, err := toolPolicyPlugin(map[string]bool{}, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, notGranted := refusal.BeforeToolCallback()(nil, fakeTool("read_file"), nil)
	for _, c := range []struct {
		name string
		err  error
		want string
	}{
		{"no such file", fmt.Errorf("read_file: %w", &fs.PathError{Op: "open", Path: "/w/x", Err: fs.ErrNotExist}), coreagentwire.ErrorClassMissing},
		{"permission denied", fmt.Errorf("read_file: %w", &fs.PathError{Op: "open", Path: "/w/x", Err: fs.ErrPermission}), coreagentwire.ErrorClassRefused},
		{"not in the grant", notGranted, coreagentwire.ErrorClassRefused},
		{"a credential file", fmt.Errorf("read_file refused: /x (%w)", permissions.ErrCredentialFile), coreagentwire.ErrorClassRefused},
		{"an escalation", fmt.Errorf("%w: read_file", permissions.ErrEscalationRefused), coreagentwire.ErrorClassRefused},
		{"a scope denial", errors.New(`read_file denied: path "/x" is outside scope and 'allow' mode does not prompt`), coreagentwire.ErrorClassOther},
		{"a text naming no such file", errors.New("open /w/x: no such file or directory"), coreagentwire.ErrorClassOther},
	} {
		if got := readErrorClass(c.err); got != c.want {
			t.Errorf("%s (%v): class %q, want %q", c.name, c.err, got, c.want)
		}
	}
	if notGranted == nil || notGranted.Error() != `tool "read_file" `+notInGrant {
		t.Errorf("the policy's refusal reads %v; its text must not change", notGranted)
	}
}

// TestAReadFailureIsTakenOnce: a class leaves the store with its call's
// result, so it never reaches a later call that reuses the id, and a call
// with no id records nothing.
func TestAReadFailureIsTakenOnce(t *testing.T) {
	r := newReadFailures()
	r.record("c1", coreagentwire.ErrorClassMissing)
	r.record("", coreagentwire.ErrorClassOther)
	if got := r.take("c1"); got != coreagentwire.ErrorClassMissing {
		t.Fatalf("take = %q, want missing", got)
	}
	if got := r.take("c1"); got != "" {
		t.Fatalf("second take = %q, want none", got)
	}
	if len(r.classes) != 0 {
		t.Fatalf("store holds %v, want nothing", r.classes)
	}
	var none *readFailures
	none.record("c1", "x")
	if got := none.take("c1"); got != "" {
		t.Fatalf("nil store take = %q", got)
	}
}
