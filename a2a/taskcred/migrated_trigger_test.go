package taskcred

import (
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
)

// migratedClaims is a migrated schedule's run (#9880): a proxy credential at
// the unattended tier with a cluster target and the migrated trigger.
func migratedClaims(now time.Time) Claims {
	c := proxyClaims(now)
	c.Tier = ReportTier
	c.Trigger = &Trigger{Name: "schedule/nightly-digest", Origin: TriggerOriginMigrated}
	return c
}

func TestAMigratedTriggerRoundTripsAtTheUnattendedTier(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	got, err := Verify(mint(t, kp, migratedClaims(now)), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("refused: %v", err)
	}
	if got.Trigger == nil || got.Trigger.Origin != TriggerOriginMigrated || got.ReportOnly(nil) {
		t.Errorf("trigger = %+v, report-only %v; want the migrated trigger and no report credential", got.Trigger, got.ReportOnly(nil))
	}
}

// A migrated trigger at any tier but unattended, or in any shape but its own,
// is refused by Mint and by Verify.
func TestAMigratedTriggerIsRefusedOffTheUnattendedTierOrWithAStream(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for name, mutate := range map[string]func(*Claims){
		"at tier read":     func(c *Claims) { c.Tier = "read" },
		"with a stream":    func(c *Claims) { c.Trigger.Stream = "nightly-digest" },
		"with a script":    func(c *Claims) { c.Trigger.Script = "feedback-prompt" },
		"on a bare source": func(c *Claims) { c.Trigger.Name = "stall-watch" },
		// No target: a migrated run is no report credential, so it names one.
		"with no target":                   func(c *Claims) { c.Target = nil },
		"with the unattended write permit": func(c *Claims) { c.Permits = []Permit{PermitVCSUnattendedWrite} },
	} {
		c := migratedClaims(now)
		mutate(&c)
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("%s: Mint accepted %+v", name, c)
		}
	}
	for name, data := range map[string]map[string]any{
		"at tier read":  {"tier": "read", "trigger": map[string]any{"name": "schedule/nightly-digest", "origin": "migrated"}},
		"with a stream": {"tier": ReportTier, "trigger": map[string]any{"name": "schedule/nightly-digest", "origin": "migrated", "stream": "nightly-digest"}},
		"with a script": {"tier": ReportTier, "trigger": map[string]any{"name": "schedule/nightly-digest", "origin": "migrated", "script": "feedback-prompt"}},
	} {
		tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
			gc.Audience = string(AudienceCredentialProxy)
			gc.Data["target"] = map[string]any{"project": "my-project", "location": "us-central1", "cluster": "prod-1"}
			for k, v := range data {
				gc.Data[k] = v
			}
		})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: Verify accepted it", name)
		}
	}
}
