package dispatch

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/authcallout"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const scheduleTriggerJSON = `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"}`

var scheduleTrigger = capability.Trigger{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit"}

// triggeredEnv is submissionEnv with a trigger beside the grant in the
// authority block, as the gateway writes a trigger's submission (#4685).
func triggeredEnv(t *testing.T, profile, taskID, capKey, trigger string, params map[string]string) *lib.Envelope {
	t.Helper()
	env := submissionEnv(t, profile, taskID, capKey, params)
	env.Authority = json.RawMessage(fmt.Sprintf(`{"grants":{"capability":{"key":%q,"revision":1}},"trigger":%s}`, capKey, trigger))
	return env
}

// scriptAdmission is triggerAdmission in Job mode: a Job runner, the
// unattended tier, and a Job template, where a script can run.
func scriptAdmission(t *testing.T) (*Dispatcher, *fakeVerifier, lib.DispatchConfig, lib.DispatchProfile, holdKey) {
	t.Helper()
	v := &fakeVerifier{}
	d := &Dispatcher{cfg: testConfig(), verifier: v, verified: map[holdKey]permit{}, jobs: newFakeJobs(0), pool: NewStaticPool()}
	prof := testProfile("tse", 1, "unattended")
	// By reference, as the operator renders it.
	prof.JobTemplateRef = &lib.DispatchJobTemplateRef{Hash: "h1"}
	snap := lib.DispatchConfig{Namespace: "kubeagents-system", Profiles: []lib.DispatchProfile{prof}}
	return d, v, snap, prof, holdKey{"tse", "unattended", lib.SubmitKindTop, "task-1"}
}

func triggerAdmission(t *testing.T) (*Dispatcher, *fakeVerifier, lib.DispatchConfig, lib.DispatchProfile, holdKey) {
	t.Helper()
	v := &fakeVerifier{}
	d := &Dispatcher{verifier: v, verified: map[holdKey]permit{}}
	prof := testProfile("tse", 1)
	snap := lib.DispatchConfig{Namespace: "kubeagents-system", Profiles: []lib.DispatchProfile{prof}}
	return d, v, snap, prof, holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
}

// The trigger the submission claims is what the verifier is asked about,
// and admission hands it on for the credential.
func TestAdmissionAsksTheVerifierAboutTheSubmissionsTrigger(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := triggerAdmission(t)
	del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", scheduleTriggerJSON, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	if got := v.triggerList(); len(got) != 1 || got[0] == nil || *got[0] != scheduleTrigger {
		t.Fatalf("verifier asked with triggers %+v; want [%+v]", got, scheduleTrigger)
	}
	if want := (taskcred.Trigger{Name: scheduleTrigger.Name, Origin: scheduleTrigger.Origin, Stream: scheduleTrigger.Stream}); adm.trigger == nil || *adm.trigger != want {
		t.Errorf("admission handed on trigger %+v; want %+v", adm.trigger, scheduleTrigger)
	}

	// No trigger in the block: the verifier is asked with none.
	d2, v2, snap2, prof2, hk2 := triggerAdmission(t)
	del2 := &envDelivery{env: submissionEnv(t, "tse", "task-1", "cap-a", clusterParams)}
	adm2, ref2, err := d2.admit(context.Background(), quietLog(), del2, snap2, prof2, hk2, time.Now())
	if err != nil || ref2 != nil {
		t.Fatalf("admit without a trigger: refusal %+v, err %v", ref2, err)
	}
	if got := v2.triggerList(); len(got) != 1 || got[0] != nil {
		t.Fatalf("verifier asked with triggers %+v; want [nil]", got)
	}
	if adm2.trigger != nil {
		t.Errorf("admission handed on trigger %+v; want none", adm2.trigger)
	}
}

// A malformed trigger is refused at admission, never read as none.
func TestAMalformedTriggerIsRefusedAtAdmission(t *testing.T) {
	t.Parallel()
	for name, trig := range map[string]string{
		"not an object":  `"schedule/a"`,
		"a bad name":     `{"name":"schedule/a.b","origin":"builtin"}`,
		"an unknown key": `{"name":"schedule/a","origin":"builtin","scope":"fleet"}`,
	} {
		d, v, snap, prof, hk := triggerAdmission(t)
		del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", trig, clusterParams)}
		_, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != ReasonVerifierRefused {
			t.Errorf("%s: refusal %+v, err %v; want a verifier refusal", name, ref, err)
		}
		if n := len(v.callList()); n != 0 {
			t.Errorf("%s: %d verifier calls; want none for a block that doesn't parse", name, n)
		}
	}
}

// A retry under the same task id that claims another trigger is checked
// again: a permit for one trigger is never stretched over another.
func TestARetryClaimingAnotherTriggerIsCheckedAgain(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := triggerAdmission(t)
	now := time.Now()
	admit := func(env *lib.Envelope) {
		t.Helper()
		if _, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: env}, snap, prof, hk, now); err != nil || ref != nil {
			t.Fatalf("admit: refusal %+v, err %v", ref, err)
		}
	}
	admit(triggeredEnv(t, "tse", "task-1", "cap-a", scheduleTriggerJSON, clusterParams))
	admit(triggeredEnv(t, "tse", "task-1", "cap-a", scheduleTriggerJSON, clusterParams)) // unchanged: reused
	if n := len(v.callList()); n != 1 {
		t.Fatalf("%d verifier calls for one submission retried unchanged; want 1", n)
	}
	admit(triggeredEnv(t, "tse", "task-1", "cap-a", `{"name":"schedule/ai-security-audit","origin":"builtin","stream":"ai-security-audit"}`, clusterParams))
	admit(submissionEnv(t, "tse", "task-1", "cap-a", clusterParams)) // the trigger dropped
	if n := len(v.callList()); n != 3 {
		t.Fatalf("%d verifier calls; want each new trigger, and its absence, checked again", n)
	}
}

// The credential-proxy token carries the admitted trigger; the bus
// credential carries none.
func TestTheProxyTokenCarriesTheAdmittedTrigger(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-1")
	b.ensure("tse", 2, 0, "read")
	w := b.worker("tse", "read", "tse-1", answerAccept, time.Second)
	ti := oneProfile("tse", 2, "tse-1")
	ti.pool.SetUID("tse", "read", "tse-1", "uid-tse-1")
	kp, pub := signingKey(t)
	b.runKeyed(ti, kp, 0)

	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindTop, "task-1"),
		triggeredEnv(t, "tse", "task-1", "cap-ok", scheduleTriggerJSON, clusterParams)); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
	}
	proxyC := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	want := taskcred.Trigger{Name: scheduleTrigger.Name, Origin: scheduleTrigger.Origin, Stream: scheduleTrigger.Stream}
	if proxyC.Trigger == nil || *proxyC.Trigger != want {
		t.Errorf("proxy token trigger %+v; want %+v", proxyC.Trigger, want)
	}
	natsC := verifyAs(t, confirms[0].TaskCredential, pub, taskcred.AudienceNATS)
	if natsC.Trigger != nil {
		t.Errorf("the bus credential carries a trigger %+v", *natsC.Trigger)
	}
}

// triggeredRun runs one task for profile tse at tier, on a keyed dispatcher
// with a worker that accepts, from a submission claiming trigger ("" for
// none) with params, and returns its one confirm, the signing key's public
// half and the dispatcher's log.
func triggeredRun(t *testing.T, tier, trigger string, params map[string]string) (lib.DispatchMessage, string, string) {
	t.Helper()
	return triggeredRunAs(t, tier, "", &fakeVerifier{}, trigger, params)
}

// triggeredRunAs is triggeredRun for a profile whose unattended-mode tier is
// unattendedTier ("" for none beyond the built-in one), checked by v.
func triggeredRunAs(t *testing.T, tier, unattendedTier string, v Verifier, trigger string, params map[string]string) (lib.DispatchMessage, string, string) {
	t.Helper()
	b := newBus(t, "tse-1")
	tiers := []string{"read", "unattended"}
	if tier != "read" && tier != "unattended" {
		tiers = append(tiers, tier)
	}
	b.ensure("tse", 2, 0, tiers...)
	w := b.worker("tse", tier, "tse-1", answerAccept, time.Second)
	ti := oneProfile("tse", 2)
	ti.update(func(c *lib.DispatchConfig) {
		c.Profiles[0] = testProfile("tse", 2, tiers...)
		c.Profiles[0].UnattendedTier = unattendedTier
	})
	ti.pool.Set("tse", tier, "tse-1")
	ti.pool.SetUID("tse", tier, "tse-1", "uid-tse-1")
	kp, pub := signingKey(t)
	logs := &syncBuffer{}
	b.runKeyedWith(ti, kp, 0, v, func(d *Dispatcher) {
		d.log = slog.New(slog.NewTextHandler(logs, nil))
	})
	env := submissionEnv(t, "tse", "task-1", "cap-ok", params)
	if trigger != "" {
		env = triggeredEnv(t, "tse", "task-1", "cap-ok", trigger, params)
	}
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", tier, lib.SubmitKindTop, "task-1"), env); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].TaskCredential == "" {
		t.Fatalf("%d confirms; want one carrying a task credential", len(confirms))
	}
	return confirms[0], pub, logs.String()
}

// The bus credential never carries a target or a trigger, whatever the
// proxy token carries.
func checkBusCredentialIsBare(t *testing.T, confirm lib.DispatchMessage, pub string) {
	t.Helper()
	natsC := verifyAs(t, confirm.TaskCredential, pub, taskcred.AudienceNATS)
	if natsC.Target != nil || natsC.Trigger != nil {
		t.Errorf("the bus credential carries target %+v, trigger %+v", natsC.Target, natsC.Trigger)
	}
}

// An unattended task a trigger started, naming no cluster, gets a report
// credential (#5619): a credential-proxy token with no target and the
// admitted trigger. Only its jti is logged, never the token.
func TestAnUnattendedTriggeredTaskWithNoClusterGetsAReportCredential(t *testing.T) {
	t.Parallel()
	confirm, pub, logs := triggeredRun(t, "unattended", scheduleTriggerJSON, nil)
	if confirm.ProxyToken == "" {
		t.Fatal("no proxy token on the confirm; want a report credential")
	}
	proxyC := verifyAs(t, confirm.ProxyToken, pub, taskcred.AudienceCredentialProxy)
	want := taskcred.Trigger{Name: scheduleTrigger.Name, Origin: scheduleTrigger.Origin, Stream: scheduleTrigger.Stream}
	if proxyC.Target != nil || proxyC.Trigger == nil || *proxyC.Trigger != want || proxyC.Tier != taskcred.ReportTier {
		t.Errorf("proxy token: tier %q, target %+v, trigger %+v; want %q, none, %+v", proxyC.Tier, proxyC.Target, proxyC.Trigger, taskcred.ReportTier, want)
	}
	checkBusCredentialIsBare(t, confirm, pub)
	if strings.Contains(logs, "trigger dropped") {
		t.Errorf("a minted report credential was logged as dropped:\n%s", logs)
	}
	if strings.Contains(logs, confirm.ProxyToken) || !strings.Contains(logs, proxyC.ID) {
		t.Errorf("the log should name the report credential's jti and never the token:\n%s", logs)
	}
}

// An unattended task with no trigger, naming no cluster, gets no proxy
// token: with no trigger there is no report credential.
func TestAnUnattendedTaskWithNoTriggerOrClusterGetsNoProxyToken(t *testing.T) {
	t.Parallel()
	confirm, pub, _ := triggeredRun(t, "unattended", "", nil)
	if confirm.ProxyToken != "" {
		t.Errorf("an unattended task with no trigger and no cluster got a proxy token")
	}
	checkBusCredentialIsBare(t, confirm, pub)
}

// A read task naming no cluster gets no proxy token, with a trigger or
// without. A grant binds a trigger only at the unattended tier, so the
// triggered case shouldn't happen; it is logged as dropped, and nothing is
// minted for it.
func TestAReadTaskWithNoClusterGetsNoProxyToken(t *testing.T) {
	t.Parallel()
	confirm, pub, _ := triggeredRun(t, "read", "", nil)
	if confirm.ProxyToken != "" {
		t.Errorf("a read task with no cluster got a proxy token")
	}
	checkBusCredentialIsBare(t, confirm, pub)

	confirm, pub, logs := triggeredRun(t, "read", scheduleTriggerJSON, nil)
	if confirm.ProxyToken != "" {
		t.Errorf("a read task with a trigger and no cluster got a proxy token")
	}
	checkBusCredentialIsBare(t, confirm, pub)
	if !strings.Contains(logs, "trigger dropped") || !strings.Contains(logs, scheduleTrigger.Name) {
		t.Errorf("no log line for the dropped trigger in:\n%s", logs)
	}
}

// A task at a custom tier that is not in unattended mode for its profile
// gets no report credential: the mint keys on the tier's mode, and a trigger
// that reached an interactive-mode tier anyway is dropped, not minted.
func TestACustomTierWithATriggerAndNoClusterGetsNoProxyToken(t *testing.T) {
	t.Parallel()
	confirm, pub, logs := triggeredRun(t, "nightly", scheduleTriggerJSON, nil)
	if confirm.ProxyToken != "" {
		t.Errorf("a task at a custom tier got a proxy token with no cluster")
	}
	checkBusCredentialIsBare(t, confirm, pub)
	if !strings.Contains(logs, "trigger dropped") {
		t.Errorf("no log line for the dropped trigger in:\n%s", logs)
	}
}

// nightlyUnattended is the tier table of a profile whose unattended-mode tier
// is nightly: the mode the dispatcher minted with, for reading the
// credential back.
func nightlyUnattended(tier string) bool { return tier == "nightly" }

// A task at the profile's own unattended-mode tier that a trigger started,
// naming no cluster, gets a report credential as one at the built-in tier
// does: the mint keys on the tier's mode (#6091). It reads back under that
// mode, and not under taskcred's default, which knows the built-in tier
// alone, so the dispatcher's mode is what admitted it.
func TestACustomUnattendedModeTierWithATriggerAndNoClusterGetsAReportCredential(t *testing.T) {
	confirm, pub, logs := triggeredRunAs(t, "nightly", "nightly", &fakeVerifier{}, scheduleTriggerJSON, nil)
	if confirm.ProxyToken == "" {
		t.Fatalf("no proxy token on the confirm; want a report credential:\n%s", logs)
	}
	proxyC, err := taskcred.VerifyWith(confirm.ProxyToken, []string{pub}, taskcred.AudienceCredentialProxy, time.Now(),
		authcallout.DefaultTaskCredentialMaxLifetime, authcallout.TaskCredentialSkew, nightlyUnattended)
	if err != nil {
		t.Fatalf("the report credential does not verify under the profile's tier mode: %v", err)
	}
	want := taskcred.Trigger{Name: scheduleTrigger.Name, Origin: scheduleTrigger.Origin, Stream: scheduleTrigger.Stream}
	if proxyC.Tier != "nightly" || proxyC.Target != nil || proxyC.Trigger == nil || *proxyC.Trigger != want || !proxyC.ReportOnly(nightlyUnattended) {
		t.Errorf("proxy token: tier %q, target %+v, trigger %+v; want nightly, none, %+v, a report credential", proxyC.Tier, proxyC.Target, proxyC.Trigger, want)
	}
	if _, err := taskcred.Verify(confirm.ProxyToken, []string{pub}, taskcred.AudienceCredentialProxy, time.Now(),
		authcallout.DefaultTaskCredentialMaxLifetime, authcallout.TaskCredentialSkew); err == nil {
		t.Error("the custom-tier report credential verifies with no tier table: taskcred's default must know the built-in tier alone")
	}
	checkBusCredentialIsBare(t, confirm, pub)
	if strings.Contains(logs, "trigger dropped") {
		t.Errorf("a minted report credential was logged as dropped:\n%s", logs)
	}
}

// grantVerifier answers with capability.PermitsProfileScript against a grant
// for exactly what it is asked about, trigger included: the verifier's own
// rules for a trigger's grant, not a fake's.
type grantVerifier struct{}

func (grantVerifier) CheckProfileRun(_ context.Context, _ capability.Ref, profile string, tier capability.Tier, target capability.Scope, trigger *capability.Trigger, childScript string, claims capability.RunClaims) (capability.Response, error) {
	g := capability.Entry{Tier: tier, Scope: target, Profile: profile, Trigger: trigger}
	checked, err := capability.PermitsProfileScript(g, profile, tier, target, trigger, childScript, claims)
	return capability.Response{Allowed: err == nil, RunClaimsChecked: checked}, err
}

// End to end on the Go side (#6091): a schedule's grant at a custom
// unattended-mode tier carries the trigger, the verifier permits the run on
// it, and the dispatcher mints the report credential. The broker's half is
// test_credential_proxy_profile's CustomTierReportCredentialTest, on a
// credential of the same shape.
func TestAScheduleGrantAtACustomUnattendedModeTierEndsInAReportCredential(t *testing.T) {
	t.Cleanup(func() { capability.LoadTiers(nil) })
	if skipped := capability.LoadTiers([]capability.TierDefinition{{Name: "nightly", Mode: capability.TierModeUnattended}}); len(skipped) != 0 {
		t.Fatalf("the tier definition was skipped: %v", skipped)
	}
	grant := capability.Entry{Tier: "nightly", Scope: "project/p", Delegate: "dispatcher", Profile: "tse", Trigger: &scheduleTrigger}
	if err := grant.Validate(); err != nil {
		t.Fatalf("a grant binding a trigger at a custom unattended-mode tier is refused: %v", err)
	}
	confirm, pub, logs := triggeredRunAs(t, "nightly", "nightly", grantVerifier{}, scheduleTriggerJSON, nil)
	if confirm.ProxyToken == "" {
		t.Fatalf("no report credential minted:\n%s", logs)
	}
	proxyC, err := taskcred.VerifyWith(confirm.ProxyToken, []string{pub}, taskcred.AudienceCredentialProxy, time.Now(),
		authcallout.DefaultTaskCredentialMaxLifetime, authcallout.TaskCredentialSkew, nightlyUnattended)
	if err != nil || !proxyC.ReportOnly(nightlyUnattended) || proxyC.Trigger == nil || proxyC.Trigger.Name != scheduleTrigger.Name {
		t.Fatalf("proxy token %+v, err %v; want a report credential carrying the trigger", proxyC, err)
	}
}

// Every Go verifier still refuses a trigger at an interactive-mode tier: the
// grant (capability), and taskcred under the dispatcher's mode, where a
// trigger with no target at a tier not in unattended mode is no report
// credential.
func TestATriggerAtAnInteractiveModeTierIsRefused(t *testing.T) {
	t.Cleanup(func() { capability.LoadTiers(nil) })
	capability.LoadTiers([]capability.TierDefinition{{Name: "oncall", Mode: capability.TierModeInteractive}})
	for _, tier := range []capability.Tier{capability.TierRead, "oncall"} {
		grant := capability.Entry{Tier: tier, Scope: "project/p", Delegate: "dispatcher", Profile: "tse", Trigger: &scheduleTrigger}
		if err := grant.Validate(); err == nil {
			t.Errorf("a trigger's grant at interactive-mode tier %q validated", tier)
		}
		kp, _ := signingKey(t)
		c := taskcred.Claims{Task: "task-1", Profile: "tse", Tier: string(tier), Pod: "tse-1", PodUID: "uid-tse-1",
			Audience: taskcred.AudienceCredentialProxy, Expires: time.Now().Add(time.Minute),
			Trigger: &taskcred.Trigger{Name: scheduleTrigger.Name, Origin: scheduleTrigger.Origin}}
		for name, mode := range map[string]taskcred.UnattendedMode{"the default": nil, "the profile's mode": nightlyUnattended} {
			if _, err := taskcred.MintWith(kp, c, mode); err == nil {
				t.Errorf("taskcred minted a report credential at interactive-mode tier %q under %s", tier, name)
			}
		}
	}
	// And the dispatcher mints nothing for one.
	confirm, _, logs := triggeredRunAs(t, "oncall", "nightly", &fakeVerifier{}, scheduleTriggerJSON, nil)
	if confirm.ProxyToken != "" || !strings.Contains(logs, "trigger dropped") {
		t.Errorf("a trigger at an interactive-mode tier: proxy token %q; want none, logged as dropped:\n%s", confirm.ProxyToken, logs)
	}
}

// An unattended task a trigger started that names a cluster is unchanged:
// its proxy token carries the cluster as its target, and the trigger.
func TestAnUnattendedTriggeredTaskWithAClusterKeepsItsTarget(t *testing.T) {
	t.Parallel()
	confirm, pub, _ := triggeredRun(t, "unattended", scheduleTriggerJSON, clusterParams)
	if confirm.ProxyToken == "" {
		t.Fatal("no proxy token on the confirm")
	}
	proxyC := verifyAs(t, confirm.ProxyToken, pub, taskcred.AudienceCredentialProxy)
	wantTarget := taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}
	want := taskcred.Trigger{Name: scheduleTrigger.Name, Origin: scheduleTrigger.Origin, Stream: scheduleTrigger.Stream}
	if proxyC.Target == nil || *proxyC.Target != wantTarget || proxyC.Trigger == nil || *proxyC.Trigger != want {
		t.Errorf("proxy token: target %+v, trigger %+v; want %+v, %+v", proxyC.Target, proxyC.Trigger, wantTarget, want)
	}
	checkBusCredentialIsBare(t, confirm, pub)
}

// A task that a trigger starts, whose submission asks for no change, carries
// no permit: with a cluster target and with none, on a Job of its own, the
// only place a permit is minted. The confirmed-change permit is for a change
// that a person confirmed, and a scheduled run has no person to confirm one.
func TestATriggeredTaskWithNoChangeRequestCarriesNoPermitOnAJob(t *testing.T) {
	t.Parallel()
	for name, params := range map[string]map[string]string{"a cluster target": clusterParams, "no target": nil} {
		t.Run(name, func(t *testing.T) {
			b := newBus(t, "job-task-1")
			b.ensure("inv", 2, 0, "unattended")
			// The fake worker runs for 50 ms, so the 10 s wait for the terminal
			// below is a far backstop for a hang, not a limit on speed.
			w := b.worker("inv", "unattended", "job-task-1", answerAccept, 50*time.Millisecond)
			ti := unattendedInstall(2, nil)
			ti.pool.Set("inv", "unattended", "job-task-1")
			ti.pool.SetUID("inv", "unattended", "job-task-1", "uid-0")
			kp, pub := signingKey(t)
			b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) { d.UseJobs(newFakeJobs(0)) })

			env := triggeredEnv(t, "inv", "task-1", "cap-ok", scheduleTriggerJSON, params)
			if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("inv", "unattended", lib.SubmitKindTop, "task-1"), env); err != nil {
				t.Fatal(err)
			}
			if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
				t.Fatalf("terminal %+v", ts)
			}
			confirms := confirmsOf(w)
			if len(confirms) != 1 || confirms[0].ProxyToken == "" {
				t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
			}
			proxyC := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
			if proxyC.Trigger == nil {
				t.Fatal("the proxy token carries no trigger; the test must run a triggered task")
			}
			if proxyC.Permits != nil {
				t.Errorf("the triggered task's proxy token carries permits %v", proxyC.Permits)
			}
		})
	}
}

// The tier a report credential names is the one grants bind triggers at:
// taskcred's ReportTier (and the Python verifier's REPORT_TIER) is
// capability.TierUnattended, and the dispatcher's default unattended tier.
func TestTheReportTierIsTheUnattendedTier(t *testing.T) {
	t.Parallel()
	for name, tier := range map[string]string{
		"capability.TierUnattended": string(capability.TierUnattended),
		"DefaultUnattendedTier":     DefaultUnattendedTier,
	} {
		if tier != taskcred.ReportTier {
			t.Errorf("%s is %q, taskcred.ReportTier %q: want one name", name, tier, taskcred.ReportTier)
		}
	}
}

// An authority block of null, what every producer but the gateway's ingress
// sends, is refused for the missing capability, not as a malformed trigger.
func TestANullAuthorityIsRefusedAsNoCapability(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := triggerAdmission(t)
	env := submissionEnv(t, "tse", "task-1", "", clusterParams)
	env.Authority = json.RawMessage(`null`)
	_, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: env}, snap, prof, hk, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused || ref.detail != "the submission carries no capability" {
		t.Fatalf("refusal %+v, err %v; want the no-capability refusal", ref, err)
	}
	if n := len(v.callList()); n != 0 {
		t.Errorf("%d verifier calls; want none", n)
	}
}

// A script-run trigger (#5622) reaches the verifier and the task credential
// whole, script included: the copy into the credential drops no field.
func TestAdmissionCarriesTheTriggersScriptIntoTheCredential(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := scriptAdmission(t)
	prof.Scripts = []lib.DispatchScript{{Name: "compliance-audit", Path: lib.ScriptRoot + "compliance_audit.py", TimeoutSeconds: 60}}
	scripted := `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`
	del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", scripted, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	if got := v.triggerList(); len(got) != 1 || got[0] == nil || got[0].Script != "compliance-audit" {
		t.Fatalf("verifier asked with triggers %+v; want the script", got)
	}
	want := taskcred.Trigger{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit", Script: "compliance-audit"}
	if adm.trigger == nil || *adm.trigger != want {
		t.Errorf("admission handed on trigger %+v; want %+v", adm.trigger, want)
	}
	if adm.script == nil || *adm.script != prof.Scripts[0] {
		t.Errorf("admission handed on script %+v; want the profile's entry %+v", adm.script, prof.Scripts[0])
	}
}

// A script the profile doesn't allowlist is refused at admission, before the
// verifier is asked, whatever the grant says (#5622): the profile's list is
// where a script-run task's path comes from. The rig is in Job mode, so the
// refusal is the list's, not the Job-mode one. A trigger with no script is
// untouched by the list.
func TestAdmissionRefusesAScriptTheProfileDoesNotAllowlist(t *testing.T) {
	t.Parallel()
	scripted := `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`
	for name, scripts := range map[string][]lib.DispatchScript{
		"no scripts":     nil,
		"another script": {{Name: "stall-watch", Path: lib.ScriptRoot + "stall_watch.py", TimeoutSeconds: 60}},
	} {
		d, v, snap, prof, hk := scriptAdmission(t)
		prof.Scripts = scripts
		snap.Profiles = []lib.DispatchProfile{prof}
		del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", scripted, clusterParams)}
		adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != ReasonScriptNotAllowed || !strings.Contains(ref.detail, "allowlists no script") {
			t.Errorf("%s: refusal %+v, err %v; want %s for the allowlist", name, ref, err, ReasonScriptNotAllowed)
		}
		if adm.script != nil {
			t.Errorf("%s: admitted script %+v", name, adm.script)
		}
		if got := v.triggerList(); len(got) != 0 {
			t.Errorf("%s: the verifier was asked (%d time(s)) about a script the profile doesn't list", name, len(got))
		}
	}

	d, _, snap, prof, hk := triggerAdmission(t)
	prof.Scripts = []lib.DispatchScript{{Name: "stall-watch", Path: lib.ScriptRoot + "stall_watch.py", TimeoutSeconds: 60}}
	del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", scheduleTriggerJSON, clusterParams)}
	if _, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now()); err != nil || ref != nil {
		t.Fatalf("a trigger without a script: refusal %+v, err %v", ref, err)
	}
}

// A scriptsOnly profile (#5622) is refused any submission that names no
// script, with no trigger or with a prompt run's, before the verifier is
// asked: the gateway refuses these from the card, and this holds one an
// older gateway sent. A script run it allowlists is admitted as before.
func TestAdmissionRefusesAScriptsOnlyProfileAnythingButAScript(t *testing.T) {
	t.Parallel()
	for name, trigger := range map[string]string{"no trigger": "null", "a prompt run": scheduleTriggerJSON} {
		d, v, snap, prof, hk := scriptAdmission(t)
		prof.ScriptsOnly = true
		del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", trigger, clusterParams)}
		_, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != ReasonScriptsOnly {
			t.Errorf("%s: refusal %+v, err %v; want %s", name, ref, err, ReasonScriptsOnly)
		}
		if got := v.triggerList(); len(got) != 0 {
			t.Errorf("%s: the verifier was asked (%d time(s)) about a submission a scriptsOnly profile refuses", name, len(got))
		}
	}

	d, _, snap, prof, hk := scriptAdmission(t)
	prof.ScriptsOnly = true
	prof.Scripts = []lib.DispatchScript{{Name: "compliance-audit", Path: lib.ScriptRoot + "compliance_audit.py", TimeoutSeconds: 60}}
	scripted := `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`
	del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", scripted, clusterParams)}
	if adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now()); err != nil || ref != nil || adm.script == nil {
		t.Fatalf("a listed script on a scriptsOnly profile: refusal %+v, err %v, script %+v", ref, err, adm.script)
	}
}

// A script runs only in Job mode, where each task gets a pod of its own:
// at a tier that isn't unattended, with no Job runner, or with no Job
// template, a listed script is refused before the verifier is asked, even
// where a pool pod could take the task (as one serving unattended can).
func TestAdmissionRefusesAScriptOutsideJobMode(t *testing.T) {
	t.Parallel()
	scripted := `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`
	listed := []lib.DispatchScript{{Name: "compliance-audit", Path: lib.ScriptRoot + "compliance_audit.py", TimeoutSeconds: 60}}
	for name, edit := range map[string]func(d *Dispatcher, prof *lib.DispatchProfile, hk *holdKey){
		"read tier": func(_ *Dispatcher, prof *lib.DispatchProfile, hk *holdKey) {
			prof.Tiers = []string{"read", "unattended"}
			hk.tier = "read"
		},
		"no Job runner": func(d *Dispatcher, _ *lib.DispatchProfile, _ *holdKey) { d.jobs = nil },
		"no Job template": func(_ *Dispatcher, prof *lib.DispatchProfile, _ *holdKey) {
			prof.JobTemplateRef = nil
		},
	} {
		d, v, snap, prof, hk := scriptAdmission(t)
		prof.Scripts = listed
		pool := NewStaticPool()
		pool.Set("tse", "unattended", "pool-pod-1")
		d.pool = pool
		edit(d, &prof, &hk)
		snap.Profiles = []lib.DispatchProfile{prof}
		del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-a", scripted, clusterParams)}
		adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != ReasonScriptNotAllowed || !strings.Contains(ref.detail, "Job mode") {
			t.Errorf("%s: refusal %+v, err %v; want %s for Job mode", name, ref, err, ReasonScriptNotAllowed)
		}
		if adm.script != nil || len(v.triggerList()) != 0 {
			t.Errorf("%s: admitted script %+v, verifier asked %d time(s)", name, adm.script, len(v.triggerList()))
		}
	}
}
