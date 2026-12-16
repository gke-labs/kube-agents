package main

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// A failure exits 1 and leaves its reason on stderr and where the kubelet
// reads a container's last message from. The operator quotes that message in
// the plugin's failure condition.
func TestAFailureExitsOneAndWritesTheTerminationMessage(t *testing.T) {
	message := filepath.Join(t.TempDir(), "termination-log")
	missing := filepath.Join(t.TempDir(), "no-such-dir")
	var stderr bytes.Buffer
	if got := report(run([]string{"payload", missing, t.TempDir()}), message, &stderr); got != 1 {
		t.Fatalf("a payload run on a missing directory exited %d, want 1", got)
	}
	written, err := os.ReadFile(message)
	if err != nil {
		t.Fatalf("no termination message: %v", err)
	}
	for name, got := range map[string]string{"termination message": string(written), "stderr": stderr.String()} {
		if !strings.HasPrefix(got, messagePrefix) || !strings.Contains(got, missing) {
			t.Errorf("%s %q, want the prefix %q and the path %s", name, got, messagePrefix, missing)
		}
	}
}

func TestAUsageErrorIsAFailureThatNamesTheUsage(t *testing.T) {
	for _, args := range [][]string{nil, {"install"}, {"plugin"}, {"payload", "/src"}, {"copy", "/dst"}, {"plugin", "/dst", "extra"}} {
		message := filepath.Join(t.TempDir(), "termination-log")
		var stderr bytes.Buffer
		if got := report(run(args), message, &stderr); got != 1 {
			t.Errorf("run(%v) exited %d, want 1", args, got)
		}
		if written, _ := os.ReadFile(message); !strings.Contains(string(written), usage) {
			t.Errorf("run(%v) wrote %q, want the usage line", args, written)
		}
	}
}

func TestSuccessWritesNoTerminationMessage(t *testing.T) {
	src := t.TempDir()
	if err := os.WriteFile(filepath.Join(src, "f"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	message := filepath.Join(t.TempDir(), "termination-log")
	var stderr bytes.Buffer
	if got := report(run([]string{"payload", src, t.TempDir()}), message, &stderr); got != 0 {
		t.Fatalf("a payload run exited %d (%s), want 0", got, stderr.String())
	}
	if _, err := os.Stat(message); err == nil || stderr.Len() != 0 {
		t.Errorf("a run with no failure wrote a termination message or stderr %q", stderr.String())
	}
}
