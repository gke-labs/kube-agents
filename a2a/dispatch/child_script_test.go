package dispatch

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

var stallWatch = lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "stall_watch.py", TimeoutSeconds: 30}

// childScriptEnv is a child submission whose authority block carries the
// child-script claim (#8282): raw is the claim's JSON value, "" for none.
func childScriptEnv(t *testing.T, capKey, raw string, params map[string]string) *lib.Envelope {
	t.Helper()
	env := submissionEnv(t, "tse", "task-1", capKey, params)
	block := fmt.Sprintf(`{"grants":{"capability":{"key":%q,"revision":1}}`, capKey)
	if raw != "" {
		block += `,"childScript":` + raw
	}
	env.Authority = json.RawMessage(block + "}")
	return env
}

// childScriptAdmission is a read-tier child in Job mode (a Job runner and
// per-tier templates, #5646), whose profile allowlists stall-watch and whose
// grant names it.
func childScriptAdmission(t *testing.T) (*Dispatcher, *fakeVerifier, lib.DispatchConfig, lib.DispatchProfile, holdKey) {
	t.Helper()
	v := &fakeVerifier{grantScript: map[string]string{"cap-a": "stall-watch"}}
	d := &Dispatcher{cfg: testConfig(), verifier: v, verified: map[holdKey]permit{}, jobs: newFakeJobs(0), pool: NewStaticPool(), breakers: newBreakers(), now: time.Now}
	prof := testProfile("tse", 1, "read", "unattended")
	prof.JobTemplateRef = &lib.DispatchJobTemplateRef{Hash: "h1", PerTier: true}
	prof.Scripts = []lib.DispatchScript{stallWatch}
	snap := lib.DispatchConfig{Namespace: "kubeagents-system", Profiles: []lib.DispatchProfile{prof}}
	return d, v, snap, prof, holdKey{"tse", "read", lib.SubmitKindChild, "task-1"}
}

// A script child runs the one script its grant names (#8282): the claim is
// what the verifier is asked about, and admission hands it on, with the
// profile's entry for it, only because the verifier said it compared it.
func TestAScriptChildRunsTheScriptItsGrantNames(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	del := &envDelivery{env: childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	if got := v.childScriptList(); len(got) != 1 || got[0] != "stall-watch" {
		t.Fatalf("verifier asked with child scripts %q; want [stall-watch]", got)
	}
	if adm.childScript != "stall-watch" {
		t.Errorf("admission handed on child script %q; want stall-watch", adm.childScript)
	}
	if adm.script == nil || *adm.script != stallWatch {
		t.Errorf("admission handed on script %+v; want the profile's entry", adm.script)
	}
}

// A verifier from before the claim permits a script child without
// comparing its script: the child runs nothing rather than run unchecked,
// and no credential carries the claim.
func TestAScriptChildTheVerifierDidNotCompareIsRefused(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	v.uncheckedScript = true
	del := &envDelivery{env: childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused {
		t.Fatalf("refusal %+v, err %v; want %s", ref, err, ReasonVerifierRefused)
	}
	if adm.childScript != "" || adm.script != nil {
		t.Errorf("admitted child script %q, script %+v", adm.childScript, adm.script)
	}
	// The retry reuses the cached answer, and is refused the same way.
	if _, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now()); err != nil || ref == nil || ref.reason != ReasonVerifierRefused {
		t.Errorf("retry: refusal %+v, err %v; want %s", ref, err, ReasonVerifierRefused)
	}
}

// credentialChildScript is the one copy into a credential: the script only
// on an answer that says it was compared.
func TestTheCredentialCarriesAChildScriptOnlyWhenTheVerifierComparedIt(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		answer capability.Response
		want   string
	}{
		{capability.Response{Allowed: true}, ""},
		{capability.Response{Allowed: true, RunClaimsChecked: true}, ""},
		{capability.Response{Allowed: true, ChildScriptChecked: true}, "stall-watch"},
	} {
		if got := credentialChildScript("stall-watch", tc.answer); got != tc.want {
			t.Errorf("credentialChildScript(%+v) = %q; want %q", tc.answer, got, tc.want)
		}
	}
}

// With no claim, a read submission carries no child script and runs no
// script, whatever its parameters say and whatever the profile allowlists:
// a script is never taken from the request alone.
func TestNoClaimMeansNoChildScriptAndNoScript(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	params := map[string]string{"project": "proj-1", "location": "us-central1", "cluster": "prod-1", "script": "stall-watch", "child_script": "stall-watch"}
	del := &envDelivery{env: childScriptEnv(t, "cap-a", "", params)}
	// The grant names no script, so the verifier permits the plain run.
	v.grantScript = nil
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	if got := v.childScriptList(); len(got) != 1 || got[0] != "" {
		t.Errorf("verifier asked with child scripts %q; want none", got)
	}
	if adm.childScript != "" || adm.script != nil {
		t.Errorf("admitted child script %q, script %+v; want none", adm.childScript, adm.script)
	}
}

// A child script outside what it may be is refused at admission, before
// the verifier is asked: malformed, beside a trigger, not allowlisted, at
// a tier other than read, on a task that is not a child, with no cluster,
// or outside Job mode.
func TestAdmissionRefusesAChildScriptOutsideItsShape(t *testing.T) {
	t.Parallel()
	trig := `,"trigger":{"name":"schedule/a","origin":"builtin"}`
	for name, tc := range map[string]struct {
		raw    string
		params map[string]string
		edit   func(d *Dispatcher, prof *lib.DispatchProfile, hk *holdKey)
		reason string
		detail string
	}{
		"empty":            {raw: `""`, params: clusterParams, reason: ReasonVerifierRefused},
		"null":             {raw: `null`, params: clusterParams, reason: ReasonVerifierRefused},
		"not a string":     {raw: `5`, params: clusterParams, reason: ReasonVerifierRefused},
		"beside a trigger": {raw: `"stall-watch"` + trig, params: clusterParams, reason: ReasonVerifierRefused, detail: "both a trigger"},
		"not allowlisted":  {raw: `"compliance-audit"`, params: clusterParams, reason: ReasonScriptNotAllowed, detail: "allowlists no script"},
		"unattended tier": {raw: `"stall-watch"`, params: clusterParams, reason: ReasonScriptNotAllowed, detail: "only at tier read",
			edit: func(_ *Dispatcher, _ *lib.DispatchProfile, hk *holdKey) { hk.tier = "unattended" }},
		"a top-level task": {raw: `"stall-watch"`, params: clusterParams, reason: ReasonVerifierRefused, detail: "not a child",
			edit: func(_ *Dispatcher, _ *lib.DispatchProfile, hk *holdKey) { hk.kind = lib.SubmitKindTop }},
		"no cluster": {raw: `"stall-watch"`, reason: ReasonScriptNotAllowed, detail: "names no cluster"},
		"no Job runner": {raw: `"stall-watch"`, params: clusterParams, reason: ReasonScriptNotAllowed, detail: "Job mode",
			edit: func(d *Dispatcher, _ *lib.DispatchProfile, _ *holdKey) { d.jobs = nil }},
		"no per-tier template": {raw: `"stall-watch"`, params: clusterParams, reason: ReasonScriptNotAllowed, detail: "Job mode",
			edit: func(_ *Dispatcher, prof *lib.DispatchProfile, _ *holdKey) { prof.JobTemplateRef.PerTier = false }},
	} {
		d, v, snap, prof, hk := childScriptAdmission(t)
		if tc.edit != nil {
			tc.edit(d, &prof, &hk)
			snap.Profiles = []lib.DispatchProfile{prof}
		}
		del := &envDelivery{env: childScriptEnv(t, "cap-a", tc.raw, tc.params)}
		adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != tc.reason || !strings.Contains(ref.detail, tc.detail) {
			t.Errorf("%s: refusal %+v, err %v; want %s (%q)", name, ref, err, tc.reason, tc.detail)
		}
		if adm.childScript != "" || adm.script != nil {
			t.Errorf("%s: admitted child script %q, script %+v", name, adm.childScript, adm.script)
		}
		if n := len(v.callList()); n != 0 {
			t.Errorf("%s: %d verifier calls; want none", name, n)
		}
	}
}

// A grant naming another script, or none, refuses the child; and a retry
// claiming another script is checked again, never covered by the permit
// for the first.
func TestAChildScriptIsTheGrantsOrRefused(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	prof.Scripts = append(prof.Scripts, lib.DispatchScript{Name: "compliance-audit", Path: lib.ScriptRoot + "compliance_audit.py", TimeoutSeconds: 60})
	snap.Profiles = []lib.DispatchProfile{prof}
	now := time.Now()
	if _, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams)}, snap, prof, hk, now); err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	_, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: childScriptEnv(t, "cap-a", `"compliance-audit"`, clusterParams)}, snap, prof, hk, now)
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused {
		t.Errorf("another script: refusal %+v, err %v; want the verifier's refusal", ref, err)
	}
	if got := v.childScriptList(); len(got) != 2 {
		t.Errorf("verifier asked %d time(s) (%q); want the retry checked again", len(got), got)
	}
}

// End to end: a script child's credential-proxy token carries the child
// script, its confirm carries the profile's entry, and it runs on its own
// Job, never a pool pod.
func TestAScriptChildsProxyTokenCarriesItsScriptOnAJob(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "job-task-1")
	b.ensure("tse", 2, 0, "read")
	pool := b.worker("tse", "read", "tse-0", answerAccept, time.Second)
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	ti := readPermitInstall(2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.Profiles[0].Scripts = []lib.DispatchScript{stallWatch} })
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", "read", "tse-0", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	jobs := newFakeJobs(0)
	kp, pub := signingKey(t)
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{grantScript: map[string]string{"cap-ok": "stall-watch"}}, func(d *Dispatcher) { d.UseJobs(jobs) })

	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindChild, "task-1"),
		childScriptEnv(t, "cap-ok", `"stall-watch"`, clusterParams)); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	if pool.offerCount() != 0 {
		t.Errorf("the pool pod was offered the script child %d times", pool.offerCount())
	}
	confirms := confirmsOf(job)
	if len(confirms) != 1 {
		t.Fatalf("%d confirms on the Job pod, want one", len(confirms))
	}
	if got := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy).ChildScript; got != "stall-watch" {
		t.Errorf("proxy token child script %q; want stall-watch", got)
	}
	if got := confirms[0].Script; got == nil || *got != stallWatch {
		t.Errorf("confirm script %+v; want the profile's entry", got)
	}
}

// A script child's own Job stays clear of the read pool's breaker, as a
// permit task's does: an open breaker doesn't hold it back, and its finish
// leaves the breaker open, so a pool task still waits.
func TestAScriptChildRunsPastAnOpenPoolBreakerAndLeavesItOpen(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "job-task-1")
	b.ensure("tse", 2, 0, "read")
	pool := b.worker("tse", "read", "tse-0", answerAccept, time.Second)
	b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	ti := readPermitInstall(2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) {
		c.BreakerThreshold, c.BreakerCooldownSeconds = 1, 600
		c.Profiles[0].Scripts = []lib.DispatchScript{stallWatch}
	})
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", "read", "tse-0", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	kp, _ := signingKey(t)
	var d *Dispatcher
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{grantScript: map[string]string{"cap-ok": "stall-watch"}}, func(dd *Dispatcher) { d = dd; d.UseJobs(newFakeJobs(0)) })
	d.breakers.expired(d.src.Config(), "tse", "read", time.Now())

	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindChild, "task-1"),
		childScriptEnv(t, "cap-ok", `"stall-watch"`, clusterParams)); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("script child under an open pool breaker: terminal %+v, want completed", ts)
	}
	if got := d.Health().OpenBreakers; len(got) != 1 || got[0] != "tse/read" {
		t.Errorf("open breakers after the script child = %v, want tse/read still open", got)
	}
	if pool.offerCount() != 0 {
		t.Errorf("the pool pod was offered %d task(s) under the open breaker", pool.offerCount())
	}
}

// The mint puts a child script only on a task that runs on a Job of its
// own: a script child that reached a pool pod anyway (admission puts it on
// a Job) gets a proxy token with none, so the worker runs no script for it.
func TestNoChildScriptIsMintedForAPoolPod(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyed(ti, kp, 0)
	h := &holding{profile: "tse", tier: "read", kind: lib.SubmitKindChild, taskID: "task-1", childScript: "stall-watch",
		cluster: &taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}}
	for _, onJob := range []bool{false, true} {
		h.onJob = onJob
		_, proxy, _, err := d.taskCredentials(quietLog(), h, "tse-0", "uid-0", time.Now().Add(time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		got := verifyAs(t, proxy, pub, taskcred.AudienceCredentialProxy).ChildScript
		if want := map[bool]string{false: "", true: "stall-watch"}[onJob]; got != want {
			t.Errorf("onJob=%v: child script %q, want %q", onJob, got, want)
		}
	}
}

// A scriptsOnly profile (#5622) takes a script child (#8282), whose claim
// is a script run, and still holds it to every child-script check; a child
// with no claim is refused scripts-only as before.
func TestAScriptsOnlyProfileTakesAScriptChildAndNothingElse(t *testing.T) {
	t.Parallel()
	d, _, snap, prof, hk := childScriptAdmission(t)
	prof.ScriptsOnly = true
	del := &envDelivery{env: childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil || adm.childScript != "stall-watch" {
		t.Fatalf("a script child of a scriptsOnly profile: refusal %+v, err %v, child script %q", ref, err, adm.childScript)
	}

	d, _, snap, prof, hk = childScriptAdmission(t)
	prof.ScriptsOnly = true
	del = &envDelivery{env: childScriptEnv(t, "cap-a", "", clusterParams)}
	if _, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now()); err != nil || ref == nil || ref.reason != ReasonScriptsOnly {
		t.Errorf("a child with no claim: refusal %+v, err %v; want %s", ref, err, ReasonScriptsOnly)
	}

	// The claim opens the scriptsOnly door and nothing more: a script the
	// profile doesn't list is still refused by the child-script checks.
	d, v, snap, prof, hk := childScriptAdmission(t)
	prof.ScriptsOnly = true
	v.grantScript["cap-a"] = "not-listed"
	del = &envDelivery{env: childScriptEnv(t, "cap-a", `"not-listed"`, clusterParams)}
	if _, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now()); err != nil || ref == nil || ref.reason != ReasonScriptNotAllowed {
		t.Errorf("an unlisted script child: refusal %+v, err %v; want %s", ref, err, ReasonScriptNotAllowed)
	}
}
