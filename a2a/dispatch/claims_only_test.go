package dispatch

import (
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The claims-only credential (#5624, Track 7): a person's own top-level turn
// that names no cluster gets a credential-proxy token carrying its checked
// requester and interactive and nothing else, so a later schedule tool can
// read interactive from the turn.

// A top-level turn naming no cluster, whose checked claims are interactive,
// is confirmed with a claims-only proxy token bound to the task, its pod, UID,
// profile and tier, expiring with the bus credential.
func TestATopTurnNamingNoClusterGetsAClaimsOnlyCredential(t *testing.T) {
	w, pub, logs, b := claimsRun(t, &fakeVerifier{}, "read", lib.SubmitKindTop, interactiveClaims, nil)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
	}
	c := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if !c.ClaimsOnly() || c.ReportOnly() {
		t.Fatalf("proxy token %+v: ClaimsOnly %v, ReportOnly %v; want a claims-only credential", c, c.ClaimsOnly(), c.ReportOnly())
	}
	if *c.Requester != (taskcred.Requester{Backend: "slack", Subject: testSubject}) || c.Target != nil || c.Trigger != nil || c.ScheduledRun != nil || len(c.Permits) != 0 {
		t.Errorf("proxy token carries more than the requester and interactive: %+v", c)
	}
	if c.Task != "task-1" || c.Profile != "tse" || c.Tier != "read" || c.Pod != "tse-1" || c.PodUID != "uid-tse-1" || c.ID == "" {
		t.Errorf("proxy token binding: task %q profile %q tier %q pod %q uid %q jti %q", c.Task, c.Profile, c.Tier, c.Pod, c.PodUID, c.ID)
	}
	nats := verifyAs(t, confirms[0].TaskCredential, pub, taskcred.AudienceNATS)
	if !c.Expires.Equal(nats.Expires) || c.ID == nats.ID {
		t.Errorf("proxy token expires %v (jti %s), bus credential %v (jti %s); want the same expiry and distinct jtis", c.Expires, c.ID, nats.Expires, nats.ID)
	}
	if strings.Contains(logs.String(), "run claims dropped") {
		t.Errorf("claims logged as dropped though minted:\n%s", logs.String())
	}
	if strings.Contains(logs.String(), testSubject) {
		t.Errorf("the log carries the requester's subject:\n%s", logs.String())
	}
}

// A turn naming no cluster gets no proxy token at all unless the verifier
// checked its claims and they are interactive: with an older verifier, with
// a requester alone, with a requester and a scheduled run, or with no claims
// (A2A_MINT_RUN_CLAIMS off, so the gateway sends none), the task is confirmed
// as before, with no proxy token.
func TestNoClaimsOnlyCredentialWithoutCheckedInteractiveClaims(t *testing.T) {
	for name, tc := range map[string]struct {
		v      *fakeVerifier
		claims string
	}{
		"an older verifier's unchecked permit": {&fakeVerifier{uncheckedClaims: true}, interactiveClaims},
		"a requester alone":                    {&fakeVerifier{}, `"requester":` + requesterJSON},
		"a requester and a scheduled run":      {&fakeVerifier{}, `"requester":` + requesterJSON + `,"scheduledRun":` + scheduledRunJSON},
		"no claims (minting off)":              {&fakeVerifier{}, ""},
	} {
		t.Run(name, func(t *testing.T) {
			w, _, _, b := claimsRun(t, tc.v, "read", lib.SubmitKindTop, tc.claims, nil)
			if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
				t.Fatalf("terminal %+v", ts)
			}
			if c := confirmsOf(w); len(c) != 1 || c[0].ProxyToken != "" || c[0].TaskCredential == "" {
				t.Fatalf("confirms %+v; want one with a bus credential and no proxy token", c)
			}
		})
	}
}

// The mint itself, past admission: a child, a task with a trigger, a task at
// the report tier, a task whose claims aren't interactive, and one with none
// get no claims-only token; only a top-level turn with a requester and
// interactive does. Admission already refuses an interactive child
// (TestAChildClaimingInteractiveIsRefused); this holds the mint to it too.
func TestAChildNeverGetsAClaimsOnlyCredential(t *testing.T) {
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", taskcred.ReportTier, "tse-0")
	ti.pool.SetUID("tse", taskcred.ReportTier, "tse-0", "uid-0")
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyed(ti, kp, 0)
	req := &taskcred.Requester{Backend: "slack", Subject: testSubject}
	interactive := runClaims{requester: req, interactive: true}
	for _, tc := range []struct {
		name string
		h    func() *holding
		// mint is the token wanted: "" none, "claims-only", or "target"
		// (a cluster task's own, never a claims-only one).
		mint string
	}{
		{"a top-level interactive turn", func() *holding { return &holding{kind: lib.SubmitKindTop, tier: "read", claims: interactive} }, "claims-only"},
		{"a child", func() *holding { return &holding{kind: lib.SubmitKindChild, tier: "read", claims: interactive} }, ""},
		{"a task of no known kind", func() *holding { return &holding{tier: "read", claims: interactive} }, ""},
		{"a requester alone", func() *holding {
			return &holding{kind: lib.SubmitKindTop, tier: "read", claims: runClaims{requester: req}}
		}, ""},
		{"interactive with no requester", func() *holding {
			return &holding{kind: lib.SubmitKindTop, tier: "read", claims: runClaims{interactive: true}}
		}, ""},
		{"no claims", func() *holding { return &holding{kind: lib.SubmitKindTop, tier: "read"} }, ""},
		{"the report tier", func() *holding {
			return &holding{kind: lib.SubmitKindTop, tier: taskcred.ReportTier, claims: interactive}
		}, ""},
		{"a cluster task", func() *holding {
			return &holding{kind: lib.SubmitKindTop, tier: "read", claims: interactive,
				cluster: &taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}}
		}, "target"},
		{"a trigger off the report tier", func() *holding {
			return &holding{kind: lib.SubmitKindTop, tier: "read", claims: interactive,
				trigger: &taskcred.Trigger{Name: "nightly", Origin: "builtin"}}
		}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := tc.h()
			h.profile, h.taskID = "tse", "task-1"
			_, proxy, err := d.taskCredentials(quietLog(), h, "tse-0", "uid-0", time.Now().Add(time.Hour))
			if err != nil {
				t.Fatal(err)
			}
			if tc.mint == "" {
				if proxy != "" {
					t.Fatalf("minted a proxy token: %+v", verifyAs(t, proxy, pub, taskcred.AudienceCredentialProxy))
				}
				return
			}
			if proxy == "" {
				t.Fatal("no proxy token minted")
			}
			c := verifyAs(t, proxy, pub, taskcred.AudienceCredentialProxy)
			if (tc.mint == "claims-only") != c.ClaimsOnly() || (tc.mint == "target") != (c.Target != nil) {
				t.Fatalf("proxy token %+v (ClaimsOnly %v); want %s", c, c.ClaimsOnly(), tc.mint)
			}
		})
	}
	// A scheduled run beside interactive (no grant binds that) is never
	// minted onto the claims-only token.
	h := holding{profile: "tse", taskID: "task-1", kind: lib.SubmitKindTop, tier: "read",
		claims: runClaims{requester: req, interactive: true, scheduledRun: &taskcred.ScheduledRun{Origin: "user", Schedule: "kubeagents-system/nightly"}}}
	_, proxy, err := d.taskCredentials(quietLog(), &h, "tse-0", "uid-0", time.Now().Add(time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	if c := verifyAs(t, proxy, pub, taskcred.AudienceCredentialProxy); !c.ClaimsOnly() || c.ScheduledRun != nil {
		t.Fatalf("proxy token %+v; want claims-only with no scheduled run", c)
	}
}

// The planner's three-layer test, layer 2 (layer 1 is capability's
// TestAStrippedRequestNeverPassesAClaimGatedCheck; layer 3 is the broker's
// test_a_stripped_request_never_passes_a_claim_gated_check): a stripped
// submission, its run claims removed, against a grant that binds requester
// and interactive never yields a claims-only credential. The verifier holds
// the claims equal both ways, so it refuses; and a verifier that permits
// without comparing them (an older one) leaves the task with no claims, so
// nothing is minted either.
func TestAStrippedRequestNeverPassesAClaimGatedCheck(t *testing.T) {
	grant := map[string]capability.RunClaims{"cap-ok": {Requester: &testRequester, Interactive: true}}
	for name, stripped := range map[string]string{
		"every claim stripped":   "",
		"interactive stripped":   `"requester":` + requesterJSON,
		"the requester stripped": `"interactive":true`,
	} {
		t.Run(name, func(t *testing.T) {
			v := &fakeVerifier{grantClaims: grant}
			w, _, _, b := claimsRun(t, v, "read", lib.SubmitKindTop, stripped, nil)
			ts := b.waitTerminal("task-1", 10*time.Second)
			if ts.state == lib.StateCompleted {
				t.Fatalf("terminal %+v; want the stripped request refused", ts)
			}
			for _, c := range confirmsOf(w) {
				if c.ProxyToken != "" {
					t.Fatal("a stripped request was confirmed with a proxy token")
				}
			}
		})
	}
	// An older verifier compares no claims, so it permits the stripped
	// request; the task runs with none, and gets no proxy token.
	w, _, _, b := claimsRun(t, &fakeVerifier{uncheckedClaims: true}, "read", lib.SubmitKindTop, "", nil)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	if c := confirmsOf(w); len(c) != 1 || c[0].ProxyToken != "" {
		t.Fatalf("confirms %+v; want one with no proxy token", c)
	}
}
