package authcallout

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
)

// namedBinaryFor is the nats-server binary a harness taking onTheNamedBinary
// runs, or "" for an embedded server: with the option, whatever bustest.Binary
// resolves (nothing when the environment names none).
func namedBinaryFor(t *testing.T, options harnessOptions) string {
	t.Helper()
	if !options.namedBinary {
		return ""
	}
	return bustest.Binary(t)
}

var (
	renderedPortRe      = regexp.MustCompile(`(?m)^port: 4222$`)
	renderedHTTPRe      = regexp.MustCompile(`(?m)^http: 8222\n`)
	renderedStoreDirRe  = regexp.MustCompile(`(?m)^(\s*)store_dir: /data$`)
	renderedCalloutTORe = regexp.MustCompile(`(?m)^(\s*)timeout: 2$`)
	renderedTLSOpenRe   = regexp.MustCompile(`(?m)^tls \{$`)
)

// startRenderedOnBinary starts conf, the rendered nats.conf with the harness's
// keys and serving pair already in, on bin, and returns its client URL. It
// moves what the embedded harness moves on the parsed options, as text:
//   - the client port, so the shipped 4222 isn't bound;
//   - the monitor port, which bustest.StartProcess adds itself;
//   - the JetStream store;
//   - the connect budget, the callout's two-second timeout and the TLS
//     handshake's, lifted to the suite's (serverConnectBudget says why).
//
// Accounts, users, grants and the callout block are untouched. Each
// substitution must match exactly once, so a render that moves one of them
// fails here instead of starting a server that measures something else.
func startRenderedOnBinary(t *testing.T, bin, conf string) string {
	t.Helper()
	budget := fmt.Sprintf("%g", testDialTimeout.Seconds())
	for _, sub := range []struct {
		re   *regexp.Regexp
		with string
	}{
		{renderedPortRe, "host: 127.0.0.1\nport: -1"},
		{renderedHTTPRe, ""},
		{renderedStoreDirRe, "${1}store_dir: " + quoteConf(t.TempDir())},
		{renderedCalloutTORe, "${1}timeout: " + budget},
		{renderedTLSOpenRe, "tls {\n  timeout: " + budget},
	} {
		if n := len(sub.re.FindAllStringIndex(conf, -1)); n != 1 {
			t.Fatalf("the rendered nats.conf matches %s %d times, want 1; the binary harness would start a different server", sub.re, n)
		}
		conf = sub.re.ReplaceAllString(conf, sub.with)
	}
	path := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(path, []byte(conf), 0o600); err != nil {
		t.Fatalf("writing nats.conf: %v", err)
	}
	p, err := bustest.StartProcess(t, bin, path, 20*time.Second)
	if err != nil {
		t.Fatalf("the rendered nats.conf does not start on %s: %v", bin, err)
	}
	return p.ClientURL()
}

func quoteConf(s string) string { return `"` + strings.ReplaceAll(s, `"`, `\"`) + `"` }
