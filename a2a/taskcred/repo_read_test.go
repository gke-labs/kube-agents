package taskcred

import (
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
)

// The repository-read credential (#8290): read and checked here, minted by
// nobody yet.

// repoReadClaims is a proxy credential in the repository-read shape: no
// target, repo_read, nothing else.
func repoReadClaims(now time.Time) Claims {
	c := proxyClaims(now)
	c.Target, c.RepoRead = nil, true
	return c
}

// repoReadMint hand-signs a proxy credential with no target and the given
// nats claims.
func repoReadMint(t *testing.T, kp nkeys.KeyPair, now time.Time, extra map[string]any) string {
	t.Helper()
	return handMint(t, kp, now, func(gc *jwt.GenericClaims) {
		gc.Audience = string(AudienceCredentialProxy)
		delete(gc.Data, "target")
		for k, v := range extra {
			gc.Data[k] = v
		}
	})
}

func TestARepoReadCredentialRoundTrips(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	tok := mint(t, kp, repoReadClaims(now))
	if got := string(natsBlock(t, tok)["repo_read"]); got != "true" {
		t.Fatalf("repo_read = %s", got)
	}
	got, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("refused: %v", err)
	}
	if !got.RepoRead || !got.RepoReadOnly() {
		t.Fatalf("claims = %+v, want a repository-read credential", got)
	}
	if got.ClaimsOnly() || got.ReportOnly() {
		t.Fatal("a repository-read credential reads as claims-only or report-only")
	}
	if _, ok := natsBlock(t, mint(t, kp, proxyClaims(now)))["repo_read"]; ok {
		t.Fatal("a credential that does not claim repo_read carries the key")
	}

	// A requester may come with it: a task below a person's turn carries one.
	c := repoReadClaims(now)
	c.Requester = &testRequester
	got, err = Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil || !got.RepoReadOnly() {
		t.Fatalf("with a requester: %+v, %v", got, err)
	}
}

// The planner's condition: a write permit never rides on the repository-read
// kind, at Mint or at Verify.
func TestARepoReadCredentialCarryingAWritePermitIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for _, p := range []Permit{PermitVCSProposalCreate, PermitVCSUnattendedWrite} {
		c := repoReadClaims(now)
		c.Permits = []Permit{p}
		if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), "repository-read task credential carries a permit") {
			t.Errorf("Mint of repo_read with %s: %v, want it refused for the permit", p, err)
		}
		tok := repoReadMint(t, kp, now, map[string]any{"repo_read": true, "permits": []string{string(p)}})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "carries a permit") {
			t.Errorf("Verify of repo_read with %s: %v, want it refused for the permit", p, err)
		}
	}
}

func TestARepoReadClaimIsForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := validClaims(now) // nats
	c.RepoRead = true
	if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), `only "credential-proxy" does`) {
		t.Fatalf("Mint on a nats credential: %v", err)
	}
	tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) { gc.Data["repo_read"] = true })
	if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "may not carry repo_read") {
		t.Fatalf("Verify of repo_read on a nats credential: %v, want it refused for the claim", err)
	}
}

func TestMintRefusesABadRepoRead(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	trig := Trigger{Name: "schedule/a", Origin: "builtin", Stream: "a"}
	for name, edit := range map[string]func(*Claims){
		"with a target":                     func(c *Claims) { c.Target = &Target{Project: "p", Location: "l", Cluster: "c"} },
		"with a trigger":                    func(c *Claims) { c.Trigger = &trig },
		"interactive":                       func(c *Claims) { c.Requester, c.Interactive = &testRequester, true },
		"with a scheduled run":              func(c *Claims) { c.ScheduledRun = &testScheduledRun },
		"with a report run":                 func(c *Claims) { c.ReportRun = &testReportRun },
		"at the report tier":                func(c *Claims) { c.Tier = ReportTier },
		"at the report tier with a trigger": func(c *Claims) { c.Tier, c.Trigger = ReportTier, &trig },
	} {
		c := repoReadClaims(now)
		edit(&c)
		if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), "repository-read task credential") {
			t.Errorf("%s: Mint err = %v, want it refused as a repository-read shape", name, err)
		}
	}
}

func TestVerifyRefusesRepoReadPresentAndNotTrue(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	if _, err := Verify(repoReadMint(t, kp, now, map[string]any{"repo_read": true}), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("control refused: %v", err)
	}
	// false and null decode; the not-true rule refuses them.
	for name, v := range map[string]any{"false": false, "null": nil} {
		tok := repoReadMint(t, kp, now, map[string]any{"repo_read": v})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "repo_read is present and not true") {
			t.Errorf("repo_read %s: %v, want it refused as not true", name, err)
		}
	}
	// Other types fail to decode.
	for name, v := range map[string]any{"a string": "true", "a number": 1} {
		tok := repoReadMint(t, kp, now, map[string]any{"repo_read": v})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
			t.Errorf("repo_read %s: Verify accepted it", name)
		}
	}
}
