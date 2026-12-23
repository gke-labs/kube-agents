package taskcred

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
)

// The audit-report-read credential
// (docs/designs/platform-as-profile-persona.md row 12): read and checked
// here, and minted by nobody in this release. Mint refuses it, so each
// credential below is signed by hand.

// auditReportReadMint hand-signs a proxy credential with no target, at the
// read tier, with the given nats claims.
func auditReportReadMint(t *testing.T, kp nkeys.KeyPair, now time.Time, extra map[string]any) string {
	t.Helper()
	return handMint(t, kp, now, func(gc *jwt.GenericClaims) {
		gc.Audience = string(AudienceCredentialProxy)
		for k, v := range extra {
			gc.Data[k] = v
		}
	})
}

func TestAnAuditReportReadCredentialVerifies(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	got, err := Verify(auditReportReadMint(t, kp, now, map[string]any{"audit_report_read": true}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("refused: %v", err)
	}
	if !got.AuditReportRead || !got.AuditReportReadOnly() || got.Target != nil || got.Tier != AuditReportReadTier {
		t.Fatalf("claims = %+v, want an audit-report-read credential", got)
	}
	// It is no other shape that omits a target, so no reader takes it for a
	// report credential, a claims-only one or a repository-read one.
	if got.ReportOnly(nil) || got.ClaimsOnly(nil) || got.RepoReadOnly(nil) {
		t.Fatal("an audit-report-read credential reads as report-only, claims-only or repository-read")
	}

	// A requester may come with it.
	req := map[string]any{"backend": testRequester.Backend, "subject": testRequester.Subject}
	got, err = Verify(auditReportReadMint(t, kp, now, map[string]any{"audit_report_read": true, "requester": req}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil || !got.AuditReportReadOnly() || got.Requester == nil || *got.Requester != testRequester {
		t.Fatalf("with a requester: %+v, %v", got, err)
	}

	// The other shapes do not read as this one.
	for name, c := range map[string]Claims{
		"a credential with a target":   proxyClaims(now),
		"a repository-read credential": repoReadClaims(now),
	} {
		back, err := Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
		if err != nil {
			t.Fatalf("%s: refused: %v", name, err)
		}
		if back.AuditReportRead || back.AuditReportReadOnly() {
			t.Errorf("%s reads as an audit-report-read credential", name)
		}
	}
}

// The broker side ships a release before anything mints the credential: Mint
// refuses the claim, in its one valid shape too, and writes the key on no
// credential.
func TestMintRefusesAnAuditReportReadCredential(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	c := proxyClaims(now)
	c.Target, c.AuditReportRead = nil, true
	if !c.AuditReportReadOnly() {
		t.Fatalf("the control is not the audit-report-read shape: %+v", c)
	}
	if tok, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), "not minted in this release") {
		t.Fatalf("Mint of an audit-report-read credential: token %q, err %v, want it refused", tok, err)
	}
	for name, c := range map[string]Claims{
		"a nats credential":            validClaims(now),
		"a credential with a target":   proxyClaims(now),
		"a repository-read credential": repoReadClaims(now),
	} {
		if _, ok := natsBlock(t, mint(t, kp, c))["audit_report_read"]; ok {
			t.Errorf("%s carries the key audit_report_read", name)
		}
	}
}

// The terms of the shape: never a permit, no target, no claim of a schedule
// (a trigger, a scheduled run), no child script, no interactive, no
// repo_read, and the read tier only. Verify refuses the claim beside each. A
// task below a scheduled chain that carries none of these claims is not told
// apart by the shape: the minter must hold that.
func TestVerifyRefusesAnAuditReportReadCredentialBesideAnotherClaim(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	req := map[string]any{"backend": testRequester.Backend, "subject": testRequester.Subject}
	for name, extra := range map[string]map[string]any{
		"a write permit":                {"permits": []string{string(PermitVCSProposalCreate)}},
		"the unattended write permit":   {"permits": []string{string(PermitVCSUnattendedWrite)}},
		"a cluster target":              {"target": map[string]any{"project": "my-project", "location": "us-central1", "cluster": "prod-1"}},
		"a project target":              {"target": map[string]any{"project": "my-project"}},
		"a builtin schedule trigger":    {"trigger": map[string]any{"name": "schedule/a", "origin": "builtin", "stream": "a"}},
		"a migrated schedule trigger":   {"trigger": map[string]any{"name": "schedule/a", "origin": "migrated"}},
		"a scheduled run":               {"scheduled_run": map[string]any{"origin": testScheduledRun.Origin, "schedule": testScheduledRun.Schedule}},
		"interactive":                   {"requester": req, "interactive": true},
		"a child script":                {"child_script": "drift-record"},
		"repo_read":                     {"repo_read": true},
		"a custom tier":                 {"tier": "nightly"},
		"the report tier":               {"tier": ReportTier},
		"the report tier and a trigger": {"tier": ReportTier, "trigger": map[string]any{"name": "schedule/a", "origin": "builtin", "stream": "a"}},
	} {
		claims := map[string]any{"audit_report_read": true}
		for k, v := range extra {
			claims[k] = v
		}
		got, err := Verify(auditReportReadMint(t, kp, now, claims), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
		if err == nil {
			t.Errorf("with %s: Verify accepted it: %+v", name, got)
		}
	}
}

func TestAnAuditReportReadClaimIsForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) { gc.Data["audit_report_read"] = true })
	if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "may not carry audit_report_read") {
		t.Fatalf("Verify of audit_report_read on a nats credential: %v, want it refused for the claim", err)
	}
}

func TestVerifyRefusesAuditReportReadPresentAndNotTrue(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	// false and null decode; the not-true rule refuses them.
	for name, v := range map[string]any{"false": false, "null": nil} {
		tok := auditReportReadMint(t, kp, now, map[string]any{"audit_report_read": v})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "audit_report_read is present and not true") {
			t.Errorf("audit_report_read %s: %v, want it refused as not true", name, err)
		}
	}
	// Other types fail to decode.
	for name, v := range map[string]any{"a string": "true", "a number": 1} {
		tok := auditReportReadMint(t, kp, now, map[string]any{"audit_report_read": v})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
			t.Errorf("audit_report_read %s: Verify accepted it", name)
		}
	}
}

// A session credential is claims-only, so one that claims audit_report_read
// is none.
func TestASessionCredentialNeverClaimsAuditReportRead(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	keys, err := ParseSessionKeys(pub)
	if err != nil {
		t.Fatal(err)
	}
	tok := auditReportReadMint(t, kp, now, map[string]any{"audit_report_read": true})
	if _, err := VerifySession(tok, keys, now, testLifetime, testSkew); err == nil {
		t.Fatal("VerifySession accepted an audit-report-read credential")
	}
}

// The tier of the shape is the one name "read", whatever the minter's tier
// table says of another tier. Under a table in which the custom tier nightly
// runs in unattended mode and the custom tier oncall does not, VerifyWith
// refuses the claim at each of the two tiers, and takes the same credential
// at the read tier.
func TestAnAuditReportReadCredentialIsRefusedAtACustomTierOfEachMode(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	verify := func(extra map[string]any) (Claims, error) {
		extra["audit_report_read"] = true
		return VerifyWith(auditReportReadMint(t, kp, now, extra), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew, nightlyMode)
	}
	if !nightlyMode("nightly") || nightlyMode("oncall") {
		t.Fatal("the tier table of the test does not give nightly the unattended mode and oncall the other one")
	}
	if got, err := verify(map[string]any{}); err != nil || !got.AuditReportReadOnly() || got.Tier != AuditReportReadTier {
		t.Fatalf("at the read tier, under the tier table: %+v, %v", got, err)
	}
	for name, tier := range map[string]string{
		"a custom tier that is not in unattended mode": "oncall",
		"a custom tier in unattended mode":             "nightly",
	} {
		got, err := verify(map[string]any{"tier": tier})
		if err == nil {
			t.Errorf("%s: VerifyWith accepted the claim at tier %q: %+v", name, tier, got)
			continue
		}
		if !strings.Contains(err.Error(), "an audit-report-read task credential is at tier") {
			t.Errorf("%s: refused with %q, want the refusal of the tier of the shape", name, err)
		}
	}
}
