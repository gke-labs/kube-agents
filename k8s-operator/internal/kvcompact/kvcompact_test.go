package kvcompact

import (
	"bytes"
	"context"
	"path/filepath"
	"strings"
	"testing"
)

// A missing required flag is a usage error (2), named on stderr; a token
// file that can't be read fails the run (1) before any connection.
func TestMainRefusesIncompleteFlags(t *testing.T) {
	full := []string{"--server", "tls://bus:4222", "--user", "kv-compact", "--token-file", filepath.Join(t.TempDir(), "missing"), "--bucket", "session-state"}
	for i := 0; i < len(full); i += 2 {
		args := append(append([]string{}, full[:i]...), full[i+2:]...)
		var out, errOut bytes.Buffer
		if code := Main(context.Background(), args, &out, &errOut); code != 2 {
			t.Errorf("without %s: exit %d, want 2", full[i], code)
		}
		if !strings.Contains(errOut.String(), "required") {
			t.Errorf("without %s: stderr %q names no required flag", full[i], errOut.String())
		}
	}
	var out, errOut bytes.Buffer
	if code := Main(context.Background(), full, &out, &errOut); code != 1 || !strings.Contains(errOut.String(), "reading the bus token") {
		t.Errorf("unreadable token: exit %d, stderr %q; want 1 and the token named", code, errOut.String())
	}
	if code := Main(context.Background(), append(full, "--older-than", "soon"), &out, &errOut); code != 2 {
		t.Errorf("a bad --older-than: exit %d, want 2", code)
	}
}
