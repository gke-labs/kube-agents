package dispatch

import (
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The repository-read credential (#8290): a read-tier task of a profile that
// set spec.repositoryReads, naming no cluster and no trigger, gets a
// credential-proxy token with no target and no permit that claims repo_read,
// which the broker admits on its version-control read verbs alone.

// repoReadRun is claimsRun with the profile's repositoryReads set to optIn.
func repoReadRun(t *testing.T, optIn bool, tier, kind, claims string, params map[string]string) (*fakeWorker, string, *syncBuffer, *bus) {
	t.Helper()
	return repoReadRunEnv(t, optIn, tier, kind, claimedEnv(t, "tse", "task-1", "cap-ok", claims, params))
}

// repoReadRunEnv is repoReadRun publishing env as the submission.
func repoReadRunEnv(t *testing.T, optIn bool, tier, kind string, env *lib.Envelope) (*fakeWorker, string, *syncBuffer, *bus) {
	t.Helper()
	b := newBus(t, "tse-1")
	b.ensure("tse", 2, 0, "read", "unattended")
	w := b.worker("tse", tier, "tse-1", answerAccept, time.Second)
	ti := oneProfile("tse", 2)
	ti.update(func(c *lib.DispatchConfig) {
		p := testProfile("tse", 2, "read", "unattended")
		p.RepositoryReads = optIn
		c.Profiles[0] = p
	})
	ti.pool.Set("tse", tier, "tse-1")
	ti.pool.SetUID("tse", tier, "tse-1", "uid-tse-1")
	kp, pub := signingKey(t)
	logs := &syncBuffer{}
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.log = slog.New(slog.NewTextHandler(logs, nil))
	})
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", tier, kind, "task-1"), env); err != nil {
		t.Fatal(err)
	}
	return w, pub, logs, b
}

// From the submission's envelope to the confirm: a child whose authority names
// the trigger as requester (below a built-in schedule's, an event's or a user
// schedule's run) is read as below a scheduled run on its way in, so it gets
// no repository-read credential; a person's child, through the same path, does.
func TestAChildBelowATriggersRunGetsNoRepositoryReadCredentialEndToEnd(t *testing.T) {
	for name, tc := range map[string]struct {
		backend  string
		repoRead bool
	}{
		"below a trigger's run": {capability.TriggerRequesterBackend, false},
		"a person's child":      {"slack", true},
	} {
		t.Run(name, func(t *testing.T) {
			env := submissionEnv(t, "tse", "task-1", "cap-ok", nil)
			auth := gateway.BuildAuthority(gateway.NewPseudonymizer([]byte("salt")), func(string) string { return "" },
				"test:bnaylor", tc.backend, "U1001", "slack-member", "slack:C1/1", "group", []string{"U1001"}, true)
			env.Authority = auth.Render(&capability.Ref{Key: "cap-ok", Revision: 1})
			w, pub, _, b := repoReadRunEnv(t, true, "read", lib.SubmitKindChild, env)
			b.waitTerminal("task-1", 10*time.Second)
			got := false
			for _, c := range confirmsOf(w) {
				if c.ProxyToken != "" && verifyAs(t, c.ProxyToken, pub, taskcred.AudienceCredentialProxy).RepoReadOnly() {
					got = true
				}
			}
			if got != tc.repoRead {
				t.Fatalf("repository-read credential given: %v; want %v", got, tc.repoRead)
			}
		})
	}
}

// From the profile's config through admission to the confirm: an opted-in
// profile's read task naming no cluster is confirmed with a repository-read
// token bound to the task, its pod, UID, profile and tier, expiring with the
// bus credential, and the bus credential carries no repo_read.
func TestAnOptedInReadTaskNamingNoClusterGetsARepositoryReadCredential(t *testing.T) {
	for name, kind := range map[string]string{"a top-level task": lib.SubmitKindTop, "a child": lib.SubmitKindChild} {
		t.Run(name, func(t *testing.T) {
			w, pub, logs, b := repoReadRun(t, true, "read", kind, "", nil)
			if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
				t.Fatalf("terminal %+v", ts)
			}
			confirms := confirmsOf(w)
			if len(confirms) != 1 || confirms[0].ProxyToken == "" {
				t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
			}
			c := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
			if !c.RepoReadOnly() || c.ClaimsOnly() || c.ReportOnly() {
				t.Fatalf("proxy token %+v: RepoReadOnly %v, ClaimsOnly %v, ReportOnly %v; want a repository-read credential", c, c.RepoReadOnly(), c.ClaimsOnly(), c.ReportOnly())
			}
			if c.Target != nil || len(c.Permits) != 0 || c.Trigger != nil || c.Requester != nil || c.Interactive || c.ScheduledRun != nil {
				t.Errorf("proxy token carries more than repo_read: %+v", c)
			}
			if c.Task != "task-1" || c.Profile != "tse" || c.Tier != "read" || c.Pod != "tse-1" || c.PodUID != "uid-tse-1" || c.ID == "" {
				t.Errorf("proxy token binding: task %q profile %q tier %q pod %q uid %q jti %q", c.Task, c.Profile, c.Tier, c.Pod, c.PodUID, c.ID)
			}
			nats := verifyAs(t, confirms[0].TaskCredential, pub, taskcred.AudienceNATS)
			if nats.RepoRead || !c.Expires.Equal(nats.Expires) || c.ID == nats.ID {
				t.Errorf("bus credential %+v beside proxy token %+v; want no repo_read, the same expiry and distinct jtis", nats, c)
			}
			if strings.Contains(logs.String(), confirms[0].ProxyToken) || !strings.Contains(logs.String(), c.ID) {
				t.Errorf("the log should name the credential's jti and never the token:\n%s", logs.String())
			}
		})
	}
}

// A person's own turn of an opted-in profile gets the repository-read
// credential, not a claims-only one: it carries the checked requester, and
// interactive (which taskcred refuses beside repo_read) is logged as dropped
// by its key, never a value.
func TestAnOptedInInteractiveTurnGetsARepositoryReadCredentialWithTheRequester(t *testing.T) {
	w, pub, logs, b := repoReadRun(t, true, "read", lib.SubmitKindTop, interactiveClaims, nil)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
	}
	c := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if !c.RepoReadOnly() || c.ClaimsOnly() || c.Interactive || c.Requester == nil ||
		*c.Requester != (taskcred.Requester{Backend: "slack", Subject: testSubject}) {
		t.Fatalf("proxy token %+v; want a repository-read credential carrying the requester and not interactive", c)
	}
	out := logs.String()
	if !strings.Contains(out, "run claims dropped:") || !strings.Contains(out, "claims=[interactive]") || strings.Contains(out, testSubject) {
		t.Errorf("the dropped interactive claim is not logged by key alone:\n%s", out)
	}
}

// Without the opt-in nothing changes: a read task naming no cluster gets no
// proxy token, and a person's interactive turn still gets its claims-only one.
func TestWithoutTheOptInAReadTaskNamingNoClusterGetsNoRepositoryReadCredential(t *testing.T) {
	w, _, _, b := repoReadRun(t, false, "read", lib.SubmitKindTop, "", nil)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	if c := confirmsOf(w); len(c) != 1 || c[0].ProxyToken != "" || c[0].TaskCredential == "" {
		t.Fatalf("confirms %+v; want one with a bus credential and no proxy token", c)
	}
	w, pub, _, b := repoReadRun(t, false, "read", lib.SubmitKindTop, interactiveClaims, nil)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a claims-only proxy token", len(confirms))
	}
	if c := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy); !c.ClaimsOnly() || c.RepoRead {
		t.Fatalf("proxy token %+v; want the claims-only credential, as before", c)
	}
}

// An opted-in profile's cluster task is minted as before: its proxy token
// carries the cluster as its target and no repo_read.
func TestAnOptedInClusterTaskKeepsItsTarget(t *testing.T) {
	w, pub, _, b := repoReadRun(t, true, "read", lib.SubmitKindTop, "", clusterParams)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
	}
	c := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	want := taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}
	if c.Target == nil || *c.Target != want || c.RepoRead {
		t.Fatalf("proxy token %+v; want target %+v and no repo_read", c, want)
	}
}

// The mint itself, past admission, holds every gate: only an opted-in task
// at the read tier, not in unattended mode and not below a schedule, naming
// no cluster and no trigger, gets a repository-read token, and that token never carries a permit, even
// for a task that asked for a change on a Job of its own.
func TestTheRepositoryReadMintHoldsEveryGate(t *testing.T) {
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", taskcred.ReportTier, "tse-0")
	ti.pool.SetUID("tse", taskcred.ReportTier, "tse-0", "uid-0")
	ti.pool.Set("tse", "nightly", "tse-0")
	ti.pool.SetUID("tse", "nightly", "tse-0", "uid-0")
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyed(ti, kp, 0)
	cluster := &taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}
	trigger := &taskcred.Trigger{Name: "nightly", Origin: "builtin"}
	for _, tc := range []struct {
		name string
		h    func() *holding
		// mint is the token wanted: "" none, "repo-read", "target" (a
		// cluster task's own), or "report" (a report credential).
		mint string
	}{
		{"opted in, read, no cluster", func() *holding { return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindTop} }, "repo-read"},
		{"opted in, a child", func() *holding { return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindChild} }, "repo-read"},
		{"opted in, a child below a schedule", func() *holding {
			return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindChild, unattendedChain: true}
		}, ""},
		// A user schedule's run is a top-level task at its creator's tier with
		// no trigger: at read it gets what its creator's own turn would.
		{"opted in, a user schedule's own run at read", func() *holding {
			return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindTop,
				claims: runClaims{scheduledRun: &taskcred.ScheduledRun{Origin: "user", Schedule: "kubeagents-system/nightly"}}}
		}, "repo-read"},
		{"opted in, a change asked on a Job", func() *holding {
			return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindTop, changeRequested: true, onJob: true}
		}, "repo-read"},
		{"not opted in", func() *holding { return &holding{tier: "read", kind: lib.SubmitKindTop} }, ""},
		{"opted in, a cluster", func() *holding {
			return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindTop, cluster: cluster}
		}, "target"},
		{"opted in, a trigger off the report tier", func() *holding {
			return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindTop, trigger: trigger}
		}, ""},
		{"opted in, the report tier", func() *holding {
			return &holding{repositoryReads: true, tier: taskcred.ReportTier, kind: lib.SubmitKindTop, unattended: true}
		}, ""},
		{"opted in, the report tier with a trigger", func() *holding {
			return &holding{repositoryReads: true, tier: taskcred.ReportTier, kind: lib.SubmitKindTop, unattended: true, trigger: trigger}
		}, "report"},
		{"opted in, a custom tier", func() *holding { return &holding{repositoryReads: true, tier: "nightly", kind: lib.SubmitKindTop} }, ""},
		{"opted in, read in unattended mode", func() *holding {
			return &holding{repositoryReads: true, tier: "read", kind: lib.SubmitKindTop, unattended: true}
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
			if (tc.mint == "repo-read") != c.RepoReadOnly() || (tc.mint == "target") != (c.Target != nil) || (tc.mint == "report") != c.ReportOnly() {
				t.Fatalf("proxy token %+v (RepoReadOnly %v, ReportOnly %v); want %s", c, c.RepoReadOnly(), c.ReportOnly(), tc.mint)
			}
			if tc.mint == "repo-read" && c.ScheduledRun != nil {
				t.Fatalf("proxy token %+v carries a scheduled run; a repository-read credential never does", c)
			}
			if tc.mint != "target" && c.RepoRead != (tc.mint == "repo-read") {
				t.Fatalf("proxy token %+v: repo_read %v; want it only on a repository-read credential", c, c.RepoRead)
			}
			if c.RepoRead && len(c.Permits) != 0 {
				t.Fatalf("a repository-read token carries permits %v", c.Permits)
			}
		})
	}
}

// From the submission through admission and reserve to the confirm: a read
// child of an opted-in profile whose authority names the trigger's requester
// (a child below a built-in schedule's or an event's run, which carries no
// trigger of its own) gets no repository-read token, and a person's child,
// the same submission with a person's requester, still does.
func TestAChildBelowAScheduleOfAnOptedInProfileGetsNoRepositoryReadCredential(t *testing.T) {
	for name, tc := range map[string]struct {
		backend  string
		repoRead bool
	}{
		"below a schedule": {capability.TriggerRequesterBackend, false},
		"a person's child": {"slack", true},
	} {
		t.Run(name, func(t *testing.T) {
			b := newBus(t, "tse-1")
			b.ensure("tse", 2, 0, "read", "unattended")
			w := b.worker("tse", "read", "tse-1", answerAccept, time.Second)
			ti := oneProfile("tse", 2)
			ti.update(func(c *lib.DispatchConfig) {
				p := testProfile("tse", 2, "read", "unattended")
				p.RepositoryReads = true
				c.Profiles[0] = p
			})
			ti.pool.Set("tse", "read", "tse-1")
			ti.pool.SetUID("tse", "read", "tse-1", "uid-tse-1")
			kp, pub := signingKey(t)
			b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, nil)
			env := submissionEnv(t, "tse", "task-1", "cap-ok", nil)
			auth := gateway.BuildAuthority(gateway.NewPseudonymizer([]byte("salt")), func(string) string { return "" },
				"test:bnaylor", tc.backend, "U1001", "slack-member", "slack:C1/1", "group", []string{"U1001"}, true)
			env.Authority = auth.Render(&capability.Ref{Key: "cap-ok", Revision: 1})
			if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindChild, "task-1"), env); err != nil {
				t.Fatal(err)
			}
			if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
				t.Fatalf("terminal %+v", ts)
			}
			confirms := confirmsOf(w)
			if len(confirms) != 1 {
				t.Fatalf("%d confirms; want one", len(confirms))
			}
			got := false
			if confirms[0].ProxyToken != "" {
				got = verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy).RepoReadOnly()
			}
			if got != tc.repoRead {
				t.Fatalf("repository-read token = %v, want %v", got, tc.repoRead)
			}
		})
	}
}
