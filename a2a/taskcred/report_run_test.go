package taskcred

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
)

// The report run (#7950): read and checked here, minted by nobody yet.

var testReportRun = ReportRun{Task: "task-0123456789abcdef0123456789abcdef", Stream: "compliance-audit"}

func TestAReportRunRoundTripsOnAProxyCredential(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := proxyClaims(now)
	c.ReportRun = &testReportRun
	tok := mint(t, kp, c)
	if got := string(natsBlock(t, tok)["report_run"]); got != `{"task":"task-0123456789abcdef0123456789abcdef","stream":"compliance-audit"}` {
		t.Fatalf("report_run = %s", got)
	}
	got, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("refused: %v", err)
	}
	if got.ReportRun == nil || *got.ReportRun != testReportRun {
		t.Fatalf("report run = %+v", got.ReportRun)
	}
	if got.ClaimsOnly() {
		t.Fatal("a credential with a report run reads as claims-only")
	}
	if _, ok := natsBlock(t, mint(t, kp, proxyClaims(now)))["report_run"]; ok {
		t.Fatal("a credential with no report run carries the key")
	}
}

func TestAReportRunIsForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := validClaims(now) // nats
	c.ReportRun = &testReportRun
	if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), `only "credential-proxy" does`) {
		t.Fatalf("Mint on a nats credential: %v", err)
	}
	tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
		gc.Data["report_run"] = map[string]any{"task": testReportRun.Task, "stream": testReportRun.Stream}
	})
	if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Fatal("Verify accepted a report run on a nats credential")
	}
}

func TestAReportRunRefusesBadShapesAndCombinations(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	run := map[string]any{"task": testReportRun.Task, "stream": testReportRun.Stream}
	req := map[string]any{"backend": "slack", "subject": testRequester.Subject}
	sched := map[string]any{"origin": "user", "schedule": testScheduledRun.Schedule}
	trig := map[string]any{"name": "schedule/compliance-audit", "origin": "builtin", "stream": "compliance-audit"}
	if _, err := Verify(proxyMint(t, kp, now, map[string]any{"report_run": run}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("control refused: %v", err)
	}
	for _, tc := range []struct {
		name  string
		extra map[string]any
		want  string
	}{
		{"with a trigger", map[string]any{"report_run": run, "trigger": trig}, "both a report run and a trigger"},
		{"with a requester", map[string]any{"report_run": run, "requester": req}, "beside another run claim"},
		{"with interactive", map[string]any{"report_run": run, "requester": req, "interactive": true}, ""},
		{"with a scheduled run", map[string]any{"report_run": run, "scheduled_run": sched}, "beside another run claim"},
		{"at the report tier", map[string]any{"report_run": run, "tier": ReportTier}, "at tier"},
		{"a dotted task", map[string]any{"report_run": map[string]any{"task": "task.1", "stream": "a"}}, "report run task"},
		{"no task", map[string]any{"report_run": map[string]any{"stream": "a"}}, "report run task"},
		{"an uppercase stream", map[string]any{"report_run": map[string]any{"task": "task-1", "stream": "Audit"}}, "report run stream"},
		{"no stream", map[string]any{"report_run": map[string]any{"task": "task-1"}}, "report run stream"},
		{"a stream with a slash", map[string]any{"report_run": map[string]any{"task": "task-1", "stream": "a/b"}}, "report run stream"},
		{"an unknown key", map[string]any{"report_run": map[string]any{"task": "task-1", "stream": "a", "key": "x"}}, "unknown field"},
		{"a case-variant key", map[string]any{"report_run": map[string]any{"Task": "task-1", "stream": "a"}}, "wrong case"},
		{"a case-variant report_run", map[string]any{"Report_Run": run}, "wrong case"},
		{"a camelCase reportRun", map[string]any{"reportRun": run}, "unknown field"},
		{"a string", map[string]any{"report_run": "task-1"}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := Verify(proxyMint(t, kp, now, tc.extra), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
			if err == nil {
				t.Fatal("Verify accepted it")
			}
			if tc.want != "" && !strings.Contains(err.Error(), tc.want) {
				t.Errorf("err = %v, want it to name %q", err, tc.want)
			}
		})
	}
}

func TestMintRefusesABadReportRun(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	trig := Trigger{Name: "schedule/a", Origin: "builtin", Stream: "a"}
	for name, edit := range map[string]func(*Claims){
		"with a trigger":       func(c *Claims) { c.ReportRun, c.Trigger = &testReportRun, &trig },
		"with a requester":     func(c *Claims) { c.ReportRun, c.Requester = &testReportRun, &testRequester },
		"with a scheduled run": func(c *Claims) { c.ReportRun, c.ScheduledRun = &testReportRun, &testScheduledRun },
		"a bad stream":         func(c *Claims) { c.ReportRun = &ReportRun{Task: "task-1", Stream: "A"} },
		"a bad task":           func(c *Claims) { c.ReportRun = &ReportRun{Task: "", Stream: "a"} },
		"at the report tier":   func(c *Claims) { c.ReportRun, c.Tier = &testReportRun, ReportTier },
	} {
		c := proxyClaims(now)
		edit(&c)
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("%s: Mint accepted it", name)
		}
	}
}

// Why report_run's readers ship a release before anything mints it: a reader
// refuses any nats key it doesn't know, so a reader from before this claim
// refuses the whole credential that carries it rather than ignoring the claim.
// A key this reader doesn't know stands in for report_run as an older reader
// sees it.
func TestAReaderRefusesANatsKeyItDoesNotKnow(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	run := map[string]any{"task": testReportRun.Task, "stream": testReportRun.Stream}
	_, err := Verify(proxyMint(t, kp, now, map[string]any{"report_run_next": run}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err == nil || !strings.Contains(err.Error(), "unknown field") {
		t.Fatalf("an unknown nats key: %v, want the credential refused", err)
	}
}
