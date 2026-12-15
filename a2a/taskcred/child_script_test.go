package taskcred

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
)

// The child script (#8282): read and checked here, minted by nobody yet.

func TestAChildScriptRoundTripsOnAProxyCredential(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := proxyClaims(now)
	c.ChildScript = "drift-record"
	tok := mint(t, kp, c)
	if got := string(natsBlock(t, tok)["child_script"]); got != `"drift-record"` {
		t.Fatalf("child_script = %s", got)
	}
	got, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("refused: %v", err)
	}
	if got.ChildScript != "drift-record" {
		t.Fatalf("child script = %q", got.ChildScript)
	}
	if got.ClaimsOnly(nil) || got.ReportOnly(nil) {
		t.Fatal("a credential with a child script reads as claims-only or report-only")
	}
	// Mint omits it when empty, so a credential without one is the bytes it
	// was before the claim existed.
	if _, ok := natsBlock(t, mint(t, kp, proxyClaims(now)))["child_script"]; ok {
		t.Fatal("a credential with no child script carries the key")
	}
}

func TestAChildScriptIsForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := validClaims(now) // nats
	c.ChildScript = "drift-record"
	if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), `only "credential-proxy" does`) {
		t.Fatalf("Mint on a nats credential: %v", err)
	}
	tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) { gc.Data["child_script"] = "drift-record" })
	if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Fatal("Verify accepted a child script on a nats credential")
	}
}

func TestAChildScriptRefusesBadShapesAndCombinations(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	req := map[string]any{"backend": "slack", "subject": testRequester.Subject}
	trig := map[string]any{"name": "schedule/compliance-audit", "origin": "builtin", "stream": "compliance-audit"}
	if _, err := Verify(proxyMint(t, kp, now, map[string]any{"child_script": "drift-record"}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("control refused: %v", err)
	}
	for _, tc := range []struct {
		name  string
		extra map[string]any
		want  string
	}{
		{"present and empty", map[string]any{"child_script": ""}, "present but empty"},
		{"null", map[string]any{"child_script": nil}, "present but empty"},
		{"at the unattended tier", map[string]any{"child_script": "drift-record", "tier": "unattended"}, "not \"read\""},
		{"at another tier", map[string]any{"child_script": "drift-record", "tier": "platform"}, "not \"read\""},
		{"with a trigger", map[string]any{"child_script": "drift-record", "trigger": trig}, ""},
		{"with interactive", map[string]any{"child_script": "drift-record", "requester": req, "interactive": true}, "interactive and names a child script"},
		{"a path", map[string]any{"child_script": "../drift-record"}, "child script"},
		{"a dotted name", map[string]any{"child_script": "drift.record"}, "child script"},
		{"uppercase", map[string]any{"child_script": "Drift"}, "child script"},
		{"not a string", map[string]any{"child_script": map[string]any{"name": "drift-record"}}, ""},
		{"a case-variant key", map[string]any{"Child_Script": "drift-record"}, "wrong case"},
		{"a camelCase childScript", map[string]any{"childScript": "drift-record"}, "unknown field"},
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

func TestMintRefusesABadChildScript(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	trig := Trigger{Name: "schedule/a", Origin: "builtin", Stream: "a"}
	for name, edit := range map[string]func(*Claims){
		"with a trigger":         func(c *Claims) { c.ChildScript, c.Trigger, c.Tier = "drift-record", &trig, ReportTier },
		"at the unattended tier": func(c *Claims) { c.ChildScript, c.Tier = "drift-record", ReportTier },
		"interactive":            func(c *Claims) { c.ChildScript, c.Requester, c.Interactive = "drift-record", &testRequester, true },
		"a bad name":             func(c *Claims) { c.ChildScript = "a/b" },
	} {
		c := proxyClaims(now)
		edit(&c)
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("%s: Mint accepted it", name)
		}
	}
}
