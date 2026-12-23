package taskcred

import (
	"strings"
	"testing"
	"time"
)

// nightlyMode is a minter's tier table in which the custom tier nightly, as
// well as the built-in one, runs in unattended mode.
func nightlyMode(tier string) bool { return tier == "nightly" || tier == ReportTier }

// The shapes the tier rules decide, at tier, with no target: a report
// credential, a claims-only one, a repository-read one, and a targeted
// credential that is interactive or names a scheduled run.
func modeShapes(now time.Time, tier string) map[string]Claims {
	base := validClaims(now)
	base.Audience = AudienceCredentialProxy
	base.Tier = tier
	requester := &Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	report := base
	report.Trigger = &Trigger{Name: "schedule/compliance-audit", Origin: TriggerOriginBuiltin, Stream: "compliance-audit"}
	claimsOnly := base
	claimsOnly.Requester, claimsOnly.Interactive = requester, true
	repoRead := base
	repoRead.RepoRead = true
	interactive := claimsOnly
	interactive.Target = &fixtureTarget
	scheduled := base
	scheduled.Target = &fixtureTarget
	scheduled.ScheduledRun = &ScheduledRun{Origin: "user", Schedule: "kubeagents-system/nightly"}
	return map[string]Claims{
		"report": report, "claims-only": claimsOnly, "repository-read": repoRead,
		"interactive": interactive, "a scheduled run": scheduled,
	}
}

// The minter's mode decides the report credential's tier and every shape
// kept off an unattended-mode tier, at Mint and at Verify alike.
func TestTheTierRulesReadTheMintersMode(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for _, tc := range []struct {
		tier string
		mode UnattendedMode
		// report is whether the report shape is accepted; every other shape
		// is accepted exactly when it is not.
		report bool
	}{
		{"nightly", nightlyMode, true},
		{ReportTier, nightlyMode, true},
		{"oncall", nightlyMode, false},
		{"read", nightlyMode, false},
		// A mode that says ReportTier isn't unattended is the minter's to
		// give; taskcred follows it.
		{ReportTier, func(string) bool { return false }, false},
	} {
		for name, c := range modeShapes(now, tc.tier) {
			want := tc.report == (name == "report")
			token, err := MintWith(kp, c, tc.mode)
			if (err == nil) != want {
				t.Errorf("%s at %q: MintWith err = %v, want accepted %v", name, tc.tier, err, want)
				continue
			}
			if err != nil {
				if name != "report" && !strings.Contains(err.Error(), "unattended-mode tier") && !strings.Contains(err.Error(), "names no target") {
					t.Errorf("%s at %q: refused for %v, not the tier", name, tc.tier, err)
				}
				continue
			}
			back, err := VerifyWith(token, []string{pub}, AudienceCredentialProxy, now, DefaultMaxLifetime, Skew, tc.mode)
			if err != nil {
				t.Errorf("%s at %q: VerifyWith under the minter's mode: %v", name, tc.tier, err)
				continue
			}
			if back.ReportOnly(tc.mode) != (name == "report") || back.ClaimsOnly(tc.mode) != (name == "claims-only") ||
				back.RepoReadOnly(tc.mode) != (name == "repository-read") {
				t.Errorf("%s at %q: ReportOnly %v, ClaimsOnly %v, RepoReadOnly %v", name, tc.tier,
					back.ReportOnly(tc.mode), back.ClaimsOnly(tc.mode), back.RepoReadOnly(tc.mode))
			}
		}
	}
}

// With no mode, Mint, Verify and the shape methods keep the literal rule:
// ReportTier alone is unattended, so a custom tier carries no report
// credential and every other shape is accepted there, as before the mode.
func TestTheDefaultModeIsTheLiteralReportTier(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for _, tier := range []string{ReportTier, "nightly"} {
		for name, c := range modeShapes(now, tier) {
			want := (tier == ReportTier) == (name == "report")
			token, err := Mint(kp, c)
			if (err == nil) != want {
				t.Errorf("%s at %q: Mint err = %v, want accepted %v", name, tier, err, want)
			}
			if _, err := MintWith(kp, c, nil); (err == nil) != want {
				t.Errorf("%s at %q: MintWith(nil) err = %v, want accepted %v", name, tier, err, want)
			}
			if c.ReportOnly(nil) != (want && name == "report") || c.ClaimsOnly(nil) != (want && name == "claims-only") ||
				c.RepoReadOnly(nil) != (want && name == "repository-read") {
				t.Errorf("%s at %q: the shape methods with no mode disagree with Mint", name, tier)
			}
			if err != nil {
				continue
			}
			if _, err := Verify(token, []string{pub}, AudienceCredentialProxy, now, DefaultMaxLifetime, Skew); err != nil {
				t.Errorf("%s at %q: Verify: %v", name, tier, err)
			}
		}
	}
	// A credential minted under a mode that knows nightly is refused by a
	// reader with none: the mode is never on the wire.
	report := modeShapes(now, "nightly")["report"]
	token, err := MintWith(kp, report, nightlyMode)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Verify(token, []string{pub}, AudienceCredentialProxy, now, DefaultMaxLifetime, Skew); err == nil {
		t.Error("Verify with no mode took a report credential at a custom tier")
	}
}
