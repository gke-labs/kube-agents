package taskcred

import (
	"strings"
	"testing"
	"time"
)

// The report run (#7950) was read and never minted. The broker now computes a
// run's declared-intent record itself, on the run's own request, so the claim
// is gone: a credential carrying it is refused as any unknown key is.
func TestAReportRunIsNoClaim(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	run := map[string]any{"task": "task-0123456789abcdef0123456789abcdef", "stream": "compliance-audit"}
	if _, err := Verify(proxyMint(t, kp, now, nil), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("control refused: %v", err)
	}
	for name, extra := range map[string]map[string]any{
		"well formed":      {"report_run": run},
		"null":             {"report_run": nil},
		"case-variant key": {"Report_Run": run},
		"camelCase key":    {"reportRun": run},
	} {
		t.Run(name, func(t *testing.T) {
			_, err := Verify(proxyMint(t, kp, now, extra), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
			if err == nil || !strings.Contains(strings.ToLower(err.Error()), "report") {
				t.Fatalf("a report_run claim was not refused by name: %v", err)
			}
		})
	}
}
