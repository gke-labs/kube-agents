package taskcred

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
)

// The run claims (#4685, Track 7): read and checked here, minted by nobody yet.

var (
	testRequester    = Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	testScheduledRun = ScheduledRun{Origin: "user", Schedule: "kubeagents-system/daily-report"}
)

func TestTheRunClaimsRoundTripOnAProxyCredential(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for name, edit := range map[string]func(*Claims){
		"interactive with a requester": func(c *Claims) { c.Requester, c.Interactive = &testRequester, true },
		"a requester alone":            func(c *Claims) { c.Requester = &testRequester },
		"a scheduled run alone":        func(c *Claims) { c.ScheduledRun = &testScheduledRun },
		// A user schedule's run: its creator as requester, no interactive.
		"a scheduled run and a requester": func(c *Claims) { c.Requester, c.ScheduledRun = &testRequester, &testScheduledRun },
		"none":                            func(*Claims) {},
	} {
		c := proxyClaims(now)
		edit(&c)
		got, err := Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
		if err != nil {
			t.Errorf("%s: refused: %v", name, err)
			continue
		}
		if (got.Requester == nil) != (c.Requester == nil) || (got.Requester != nil && *got.Requester != *c.Requester) ||
			got.Interactive != c.Interactive ||
			(got.ScheduledRun == nil) != (c.ScheduledRun == nil) || (got.ScheduledRun != nil && *got.ScheduledRun != *c.ScheduledRun) {
			t.Errorf("%s: got requester %+v interactive %v scheduled run %+v, want %+v %v %+v", name,
				got.Requester, got.Interactive, got.ScheduledRun, c.Requester, c.Interactive, c.ScheduledRun)
		}
	}
}

func TestMintWritesTheRunClaimKeys(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	c := proxyClaims(now)
	nats := natsBlock(t, mint(t, kp, c))
	for _, k := range []string{"requester", "interactive", "scheduled_run"} {
		if _, ok := nats[k]; ok {
			t.Errorf("a credential with no run claims carries %q", k)
		}
	}
	c.Requester, c.Interactive = &testRequester, true
	nats = natsBlock(t, mint(t, kp, c))
	if string(nats["interactive"]) != "true" || !strings.Contains(string(nats["requester"]), `"subject":"hmac:`) {
		t.Errorf("nats block %v", nats)
	}
	c.Interactive, c.ScheduledRun = false, &testScheduledRun
	nats = natsBlock(t, mint(t, kp, c))
	if string(nats["scheduled_run"]) != `{"origin":"user","schedule":"kubeagents-system/daily-report"}` {
		t.Errorf("scheduled_run = %s", nats["scheduled_run"])
	}
}

func TestTheRunClaimsAreForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for name, claim := range map[string]map[string]any{
		"requester":     {"requester": map[string]any{"backend": "slack", "subject": testRequester.Subject}},
		"interactive":   {"requester": map[string]any{"backend": "slack", "subject": testRequester.Subject}, "interactive": true},
		"scheduled run": {"scheduled_run": map[string]any{"origin": "user", "schedule": testScheduledRun.Schedule}},
	} {
		c := validClaims(now) // nats
		c.Requester = &testRequester
		if name == "interactive" {
			c.Interactive = true
		}
		if name == "scheduled run" {
			c.Requester, c.ScheduledRun = nil, &testScheduledRun
		}
		if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), "only \"credential-proxy\" does") {
			t.Errorf("%s: Mint on a nats credential: %v", name, err)
		}
		tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
			for k, v := range claim {
				gc.Data[k] = v
			}
		})
		if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: Verify accepted it on a nats credential", name)
		}
	}
}

// proxyMint hand-signs a proxy credential with a target and extra nats claims.
func proxyMint(t *testing.T, kp nkeys.KeyPair, now time.Time, extra map[string]any) string {
	t.Helper()
	return handMint(t, kp, now, func(gc *jwt.GenericClaims) {
		gc.Audience = string(AudienceCredentialProxy)
		gc.Data["target"] = map[string]any{"project": "my-project", "location": "us-central1", "cluster": "prod-1"}
		for k, v := range extra {
			gc.Data[k] = v
		}
	})
}

func TestTheRunClaimsRefuseBadShapesAndCombinations(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	req := map[string]any{"backend": "slack", "subject": testRequester.Subject}
	run := map[string]any{"origin": "user", "schedule": testScheduledRun.Schedule}
	trig := map[string]any{"name": "schedule/a", "origin": "builtin", "stream": "a"}
	// Control: the shapes below differ from this one claim at a time.
	if _, err := Verify(proxyMint(t, kp, now, map[string]any{"requester": req, "interactive": true}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("control refused: %v", err)
	}
	for _, tc := range []struct {
		name  string
		extra map[string]any
		want  string
	}{
		{"interactive with no requester", map[string]any{"interactive": true}, "interactive and names no requester"},
		{"interactive false", map[string]any{"requester": req, "interactive": false}, "present and not true"},
		{"interactive null", map[string]any{"requester": req, "interactive": nil}, "present and not true"},
		{"interactive as a string", map[string]any{"requester": req, "interactive": "true"}, ""},
		{"interactive with a trigger", map[string]any{"requester": req, "interactive": true, "trigger": trig}, "interactive and names a trigger"},
		{"interactive with a scheduled run", map[string]any{"requester": req, "interactive": true, "scheduled_run": run}, "interactive and names a scheduled run"},
		{"a scheduled run with a trigger", map[string]any{"scheduled_run": run, "trigger": trig}, "both a scheduled run and a trigger"},
		{"interactive at the report tier", map[string]any{"requester": req, "interactive": true, "tier": ReportTier}, "at tier"},
		{"a scheduled run at the report tier", map[string]any{"scheduled_run": run, "tier": ReportTier}, "at tier"},
		{"a requester with a bad subject", map[string]any{"requester": map[string]any{"backend": "slack", "subject": "U012ABC"}}, "requester subject"},
		{"a requester with uppercase hex", map[string]any{"requester": map[string]any{"backend": "slack", "subject": "hmac:0123456789ABCDEF0123456789abcdef"}}, "requester subject"},
		{"a requester with a dotted backend", map[string]any{"requester": map[string]any{"backend": "sl.ack", "subject": testRequester.Subject}}, "requester backend"},
		{"a requester with no subject", map[string]any{"requester": map[string]any{"backend": "slack"}}, "requester subject"},
		{"a requester with an unknown key", map[string]any{"requester": map[string]any{"backend": "slack", "subject": testRequester.Subject, "name": "x"}}, "unknown field"},
		{"a requester with a case-variant key", map[string]any{"requester": map[string]any{"Backend": "slack", "subject": testRequester.Subject}}, "wrong case"},
		{"a requester that is a string", map[string]any{"requester": "slack"}, ""},
		{"a scheduled run with a builtin origin", map[string]any{"scheduled_run": map[string]any{"origin": "builtin", "schedule": testScheduledRun.Schedule}}, "scheduled run origin"},
		{"a scheduled run with no namespace", map[string]any{"scheduled_run": map[string]any{"origin": "user", "schedule": "daily"}}, "scheduled run schedule"},
		{"a scheduled run with a dotted name", map[string]any{"scheduled_run": map[string]any{"origin": "user", "schedule": "ns/a.b"}}, "scheduled run schedule"},
		{"a scheduled run with three segments", map[string]any{"scheduled_run": map[string]any{"origin": "user", "schedule": "ns/a/b"}}, "scheduled run schedule"},
		{"a scheduled run with an unknown key", map[string]any{"scheduled_run": map[string]any{"origin": "user", "schedule": "ns/a", "stream": "a"}}, "unknown field"},
		{"a scheduled run with a case-variant key", map[string]any{"scheduled_run": map[string]any{"origin": "user", "SCHEDULE": "ns/a"}}, "wrong case"},
		{"a case-variant scheduled_run", map[string]any{"Scheduled_Run": run}, "wrong case"},
		{"a camelCase scheduledRun", map[string]any{"scheduledRun": run}, "unknown field"},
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

// Mint holds the same rules, so the dispatcher can never mint a shape the
// verifiers refuse.
func TestMintRefusesBadRunClaims(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	trig := Trigger{Name: "schedule/a", Origin: "builtin", Stream: "a"}
	for name, edit := range map[string]func(*Claims){
		"interactive with no requester":    func(c *Claims) { c.Interactive = true },
		"interactive with a trigger":       func(c *Claims) { c.Requester, c.Interactive, c.Trigger = &testRequester, true, &trig },
		"interactive with a scheduled run": func(c *Claims) { c.Requester, c.Interactive, c.ScheduledRun = &testRequester, true, &testScheduledRun },
		"a scheduled run with a trigger":   func(c *Claims) { c.ScheduledRun, c.Trigger = &testScheduledRun, &trig },
		"a bad requester":                  func(c *Claims) { c.Requester = &Requester{Backend: "slack", Subject: "U1"} },
		"a bad scheduled run":              func(c *Claims) { c.ScheduledRun = &ScheduledRun{Origin: "builtin", Schedule: "ns/a"} },
	} {
		c := proxyClaims(now)
		edit(&c)
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("%s: Mint accepted it", name)
		}
	}
}

// claimsOnlyClaims is a claims-only credential (#5624, ClaimsOnly): no
// target, a requester, interactive, and nothing else.
func claimsOnlyClaims(now time.Time) Claims {
	c := proxyClaims(now)
	c.Target, c.Requester, c.Interactive = nil, &testRequester, true
	return c
}

// handMintClaims signs c's nats block by hand, bypassing Mint's checks, so
// Verify's own refusal of a shape Mint will not make is tested too.
func handMintClaims(t *testing.T, kp nkeys.KeyPair, now time.Time, c Claims) string {
	t.Helper()
	return handMint(t, kp, now, func(gc *jwt.GenericClaims) {
		gc.Audience = string(c.Audience)
		gc.Data["tier"] = c.Tier
		if c.Target != nil {
			gc.Data["target"] = *c.Target
		}
		if len(c.Permits) > 0 {
			gc.Data["permits"] = c.Permits
		}
		if c.Trigger != nil {
			gc.Data["trigger"] = *c.Trigger
		}
		if c.Requester != nil {
			gc.Data["requester"] = *c.Requester
		}
		if c.Interactive {
			gc.Data["interactive"] = true
		}
		if c.ScheduledRun != nil {
			gc.Data["scheduled_run"] = *c.ScheduledRun
		}
	})
}

// A claims-only credential (#5624): a person's own turn's run claims on a
// proxy credential that names no target. Mint and Verify both take it, at
// any tier but ReportTier, and it is never a report credential. Every
// other targetless shape that carries run claims is refused at both.
func TestAClaimsOnlyCredential(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for _, tier := range []string{"read", "nightly"} {
		c := claimsOnlyClaims(now)
		c.Tier = tier
		got, err := Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
		if err != nil {
			t.Fatalf("tier %s: a claims-only credential was refused: %v", tier, err)
		}
		if got.Target != nil || got.Requester == nil || *got.Requester != testRequester || !got.Interactive {
			t.Errorf("tier %s: claims %+v", tier, got)
		}
		if !got.ClaimsOnly(nil) || got.ReportOnly(nil) {
			t.Errorf("tier %s: ClaimsOnly %v, ReportOnly %v; want true, false", tier, got.ClaimsOnly(nil), got.ReportOnly(nil))
		}
		if _, err := Verify(handMintClaims(t, kp, now, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
			t.Errorf("tier %s: Verify refused a hand-signed claims-only credential: %v", tier, err)
		}
	}
	// A credential with a target is never claims-only, run claims or not.
	withTarget := proxyClaims(now)
	withTarget.Requester, withTarget.Interactive = &testRequester, true
	if withTarget.ClaimsOnly(nil) || withTarget.ReportOnly(nil) {
		t.Error("a credential with a target reads as claims-only or report-only")
	}

	builtin := Trigger{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit"}
	for name, edit := range map[string]func(*Claims){
		"a requester and no interactive":  func(c *Claims) { c.Interactive = false },
		"interactive and no requester":    func(c *Claims) { c.Requester = nil },
		"a permit":                        func(c *Claims) { c.Permits = []Permit{PermitVCSProposalCreate} },
		"a trigger":                       func(c *Claims) { c.Trigger = &builtin },
		"a scheduled run":                 func(c *Claims) { c.ScheduledRun = &testScheduledRun },
		"the report tier":                 func(c *Claims) { c.Tier = ReportTier },
		"the report tier and a trigger":   func(c *Claims) { c.Tier, c.Trigger = ReportTier, &builtin },
		"a scheduled run and a requester": func(c *Claims) { c.Interactive, c.ScheduledRun = false, &testScheduledRun },
	} {
		c := claimsOnlyClaims(now)
		edit(&c)
		if c.ClaimsOnly(nil) {
			t.Errorf("%s: reads as claims-only", name)
		}
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("%s: Mint made it", name)
		}
		if _, err := Verify(handMintClaims(t, kp, now, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: Verify accepted it", name)
		}
	}
	// On the nats audience there is no claims-only shape: run claims are
	// the proxy's alone.
	c := claimsOnlyClaims(now)
	c.Audience = AudienceNATS
	if c.ClaimsOnly(nil) {
		t.Error("a nats credential reads as claims-only")
	}
	if _, err := Mint(kp, c); err == nil {
		t.Error("Mint made a nats credential carrying run claims")
	}
}
