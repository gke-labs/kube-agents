package dispatch

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const (
	testSubject       = "hmac:0123456789abcdef0123456789abcdef"
	requesterJSON     = `{"backend":"slack","subject":"` + testSubject + `"}`
	scheduledRunJSON  = `{"origin":"user","schedule":"kubeagents-system/nightly"}`
	interactiveClaims = `"requester":` + requesterJSON + `,"interactive":true`
)

var (
	testRequester    = capability.Requester{Backend: "slack", Subject: testSubject}
	testScheduledRun = capability.ScheduledRun{Origin: "user", Schedule: "kubeagents-system/nightly"}
)

// claimedEnv is submissionEnv with run claims beside the grant in the
// authority block, as the gateway will write them (piece 2b of #5624):
// claims is the JSON members to add, "" for none.
func claimedEnv(t *testing.T, profile, taskID, capKey, claims string, params map[string]string) *lib.Envelope {
	t.Helper()
	env := submissionEnv(t, profile, taskID, capKey, params)
	if claims != "" {
		claims = `,"runClaims":{` + claims + `}`
	}
	env.Authority = json.RawMessage(fmt.Sprintf(`{"grants":{"capability":{"key":%q,"revision":1}}%s}`, capKey, claims))
	return env
}

// The run claims the submission carries are what the verifier is asked
// about, and when it says it checked them admission hands them on for the
// credential.
func TestAdmissionForwardsTheRunClaimsToTheVerifier(t *testing.T) {
	d, v, snap, prof, hk := triggerAdmission(t)
	del := &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-a", interactiveClaims+`,"scheduledRun":`+scheduledRunJSON, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	got := v.claimList()
	want := capability.RunClaims{Requester: &testRequester, Interactive: true, ScheduledRun: &testScheduledRun}
	if len(got) != 1 || !sameRunClaims(got[0], want) {
		t.Fatalf("verifier asked with claims %+v; want [%+v]", got, want)
	}
	if adm.claims.requester == nil || *adm.claims.requester != (taskcred.Requester{Backend: "slack", Subject: testSubject}) ||
		!adm.claims.interactive || adm.claims.scheduledRun == nil || *adm.claims.scheduledRun != (taskcred.ScheduledRun{Origin: "user", Schedule: "kubeagents-system/nightly"}) {
		t.Errorf("admission handed on claims %+v; want all three", adm.claims)
	}

	// None in the block: the verifier is asked with none and none is handed on.
	d2, v2, snap2, prof2, hk2 := triggerAdmission(t)
	adm2, ref2, err := d2.admit(context.Background(), quietLog(), &envDelivery{env: submissionEnv(t, "tse", "task-1", "cap-a", clusterParams)}, snap2, prof2, hk2, time.Now())
	if err != nil || ref2 != nil {
		t.Fatalf("admit without claims: refusal %+v, err %v", ref2, err)
	}
	if got := v2.claimList(); len(got) != 1 || !sameRunClaims(got[0], capability.RunClaims{}) {
		t.Fatalf("verifier asked with claims %+v; want none", got)
	}
	if adm2.claims.any() {
		t.Errorf("admission handed on claims %+v; want none", adm2.claims)
	}
}

// An older verifier permits without saying it checked the claims: the task
// is admitted, and nothing of the claims is handed on. A missing or
// unchecked claim never turns into interactive or a requester.
func TestUncheckedRunClaimsAreNeverHandedOn(t *testing.T) {
	t.Parallel()
	for name, claims := range map[string]string{
		"interactive human":  interactiveClaims,
		"requester alone":    `"requester":` + requesterJSON,
		"scheduled run":      `"requester":` + requesterJSON + `,"scheduledRun":` + scheduledRunJSON,
		"interactive alone":  `"interactive":true`,
		"interactive false":  `"interactive":false`,
		"no claims":          "",
		"null object claims": `"requester":null,"scheduledRun":null`,
	} {
		d, v, snap, prof, hk := triggerAdmission(t)
		v.uncheckedClaims = true
		adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-a", claims, clusterParams)}, snap, prof, hk, time.Now())
		if err != nil || ref != nil {
			t.Fatalf("%s: an older verifier's permit refused the task: refusal %+v, err %v", name, ref, err)
		}
		if adm.claims.any() {
			t.Errorf("%s: unchecked claims handed on: %+v", name, adm.claims)
		}
	}
	// Checked, a claim the block lacks stays absent: scheduledRun alone
	// never brings a requester or interactive with it.
	d, _, snap, prof, hk := triggerAdmission(t)
	adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-a", `"scheduledRun":`+scheduledRunJSON, clusterParams)}, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	if adm.claims.requester != nil || adm.claims.interactive || adm.claims.scheduledRun == nil {
		t.Errorf("claims %+v; want the scheduled run alone", adm.claims)
	}
}

// Malformed run claims are refused at admission, never read as none, and
// the verifier is never asked.
func TestMalformedRunClaimsAreRefusedAtAdmission(t *testing.T) {
	t.Parallel()
	for name, claims := range map[string]string{
		"a bad requester":        `"requester":{"backend":"slack","subject":"alice"}`,
		"interactive a string":   `"interactive":"true"`,
		"interactive twice":      `"interactive":true,"interactive":false`,
		"a case twin":            `"Interactive":true`,
		"a null inside":          `"requester":{"backend":"slack","subject":null}`,
		"a bad scheduled run":    `"scheduledRun":{"origin":"builtin","schedule":"a/b"}`,
		"interactive null":       `"interactive":null`,
		"requester not a object": `"requester":"slack"`,
	} {
		d, v, snap, prof, hk := triggerAdmission(t)
		_, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-a", claims, clusterParams)}, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != ReasonVerifierRefused || ref.detail != "the authority block's run claims are not well-formed" {
			t.Errorf("%s: refusal %+v, err %v; want the run-claims refusal", name, ref, err)
		}
		if n := len(v.callList()); n != 0 {
			t.Errorf("%s: %d verifier calls; want none", name, n)
		}
	}
}

// A retry under the same task id that claims other run claims is checked
// again: a permit for one set of claims is never stretched over another.
// A reused permit hands on the claims only if the verifier checked them.
func TestARetryClaimingOtherRunClaimsIsCheckedAgain(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := triggerAdmission(t)
	now := time.Now()
	admit := func(claims string) admitted {
		t.Helper()
		adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-a", claims, clusterParams)}, snap, prof, hk, now)
		if err != nil || ref != nil {
			t.Fatalf("admit: refusal %+v, err %v", ref, err)
		}
		return adm
	}
	admit(interactiveClaims)
	if adm := admit(interactiveClaims); !adm.claims.interactive { // unchanged: reused
		t.Errorf("a reused checked permit dropped the claims: %+v", adm.claims)
	}
	if n := len(v.callList()); n != 1 {
		t.Fatalf("%d verifier calls for one submission retried unchanged; want 1", n)
	}
	for i, claims := range []string{
		`"requester":` + requesterJSON, // interactive dropped
		`"requester":{"backend":"slack","subject":"hmac:ffffffffffffffffffffffffffffffff"}`,
		`"requester":{"backend":"chat","subject":"hmac:ffffffffffffffffffffffffffffffff"}`,
		`"requester":{"backend":"chat","subject":"hmac:ffffffffffffffffffffffffffffffff"},"scheduledRun":` + scheduledRunJSON,
		`"requester":{"backend":"chat","subject":"hmac:ffffffffffffffffffffffffffffffff"},"scheduledRun":{"origin":"user","schedule":"kubeagents-system/other"}`,
		"",
	} {
		admit(claims)
		if n := len(v.callList()); n != i+2 {
			t.Fatalf("after %q: %d verifier calls; want each new set of claims checked again", claims, n)
		}
	}

	// An unchecked permit, reused, still hands on nothing.
	d2, v2, snap2, prof2, hk2 := triggerAdmission(t)
	v2.uncheckedClaims = true
	for range 2 {
		adm, ref, err := d2.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-a", interactiveClaims, clusterParams)}, snap2, prof2, hk2, now)
		if err != nil || ref != nil || adm.claims.any() {
			t.Fatalf("unchecked: claims %+v, refusal %+v, err %v; want admitted with none", adm.claims, ref, err)
		}
	}
	if n := len(v2.callList()); n != 1 {
		t.Errorf("%d verifier calls; want the unchecked permit reused", n)
	}
}

// claimsRun runs one task for profile tse at tier with a keyed dispatcher
// whose verifier is v, from a submission of kind claiming claims, and
// returns the worker, the signing key's public half and the dispatcher's log.
func claimsRun(t *testing.T, v Verifier, tier, kind, claims string, params map[string]string) (*fakeWorker, string, *syncBuffer, *bus) {
	t.Helper()
	b := newBus(t, "tse-1")
	b.ensure("tse", 2, 0, "read", "unattended")
	w := b.worker("tse", tier, "tse-1", answerAccept, time.Second)
	ti := oneProfile("tse", 2)
	ti.update(func(c *lib.DispatchConfig) { c.Profiles[0] = testProfile("tse", 2, "read", "unattended") })
	ti.pool.Set("tse", tier, "tse-1")
	ti.pool.SetUID("tse", tier, "tse-1", "uid-tse-1")
	kp, pub := signingKey(t)
	logs := &syncBuffer{}
	b.runKeyedWith(ti, kp, 0, v, func(d *Dispatcher) {
		d.log = slog.New(slog.NewTextHandler(logs, nil))
	})
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", tier, kind, "task-1"), claimedEnv(t, "tse", "task-1", "cap-ok", claims, params)); err != nil {
		t.Fatal(err)
	}
	return w, pub, logs, b
}

// Checked claims go on the credential-proxy token, and only there: the bus
// credential carries none.
func TestTheProxyTokenCarriesCheckedRunClaims(t *testing.T) {
	t.Parallel()
	w, pub, _, b := claimsRun(t, &fakeVerifier{}, "read", lib.SubmitKindTop, interactiveClaims, clusterParams)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
	}
	proxyC := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if proxyC.Requester == nil || *proxyC.Requester != (taskcred.Requester{Backend: "slack", Subject: testSubject}) || !proxyC.Interactive || proxyC.ScheduledRun != nil {
		t.Errorf("proxy token claims: requester %+v, interactive %v, scheduled run %+v; want the requester and interactive", proxyC.Requester, proxyC.Interactive, proxyC.ScheduledRun)
	}
	natsC := verifyAs(t, confirms[0].TaskCredential, pub, taskcred.AudienceNATS)
	if natsC.Requester != nil || natsC.Interactive || natsC.ScheduledRun != nil {
		t.Errorf("the bus credential carries run claims: %+v", natsC)
	}
}

// With an older verifier (no RunClaimsChecked) the task runs as before the
// claims: its proxy token carries none, and nothing reads it as interactive
// or as a known requester.
func TestAnOlderVerifiersPermitRunsWithoutTheClaims(t *testing.T) {
	t.Parallel()
	w, pub, _, b := claimsRun(t, &fakeVerifier{uncheckedClaims: true}, "read", lib.SubmitKindTop, interactiveClaims, clusterParams)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v; want the task run without the claims", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("%d confirms; want one carrying a proxy token", len(confirms))
	}
	proxyC := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if proxyC.Requester != nil || proxyC.Interactive || proxyC.ScheduledRun != nil {
		t.Errorf("unchecked claims minted: requester %+v, interactive %v, scheduled run %+v", proxyC.Requester, proxyC.Interactive, proxyC.ScheduledRun)
	}
}

// A task that gets no credential-proxy token (no cluster, not a report
// credential, not interactive so not a claims-only one) drops its checked
// claims, and says so by field name alone, never the requester's subject.
func TestDroppedRunClaimsAreLoggedByName(t *testing.T) {
	t.Parallel()
	w, _, logs, b := claimsRun(t, &fakeVerifier{}, "read", lib.SubmitKindTop, `"requester":`+requesterJSON+`,"scheduledRun":`+scheduledRunJSON, nil)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	if c := confirmsOf(w); len(c) != 1 || c[0].ProxyToken != "" {
		t.Fatalf("confirms %d; want one with no proxy token", len(c))
	}
	out := logs.String()
	var dropped string
	for _, line := range strings.Split(out, "\n") {
		if strings.Contains(line, "run claims dropped") {
			dropped = line
			break
		}
	}
	if !strings.Contains(dropped, "requester") || !strings.Contains(dropped, "scheduled_run") {
		t.Errorf("no log line naming the dropped run claims in:\n%s", out)
	}
	if strings.Contains(out, testSubject) {
		t.Errorf("the log carries the requester's subject:\n%s", out)
	}
}

// A child claiming interactive is refused at admission, before the verifier
// is asked: a child's grant is a fresh root, not a hop capability's Narrows
// compares with its parent's, so a grant that binds interactive would pass the
// verifier. The fake's grant here does bind it, as such a grant would.
func TestAChildClaimingInteractiveIsRefused(t *testing.T) {
	childGrant := map[string]capability.RunClaims{"cap-ok": {Requester: &testRequester, Interactive: true}}

	_, _, snap, prof, _ := triggerAdmission(t)
	d := bareDispatcher()
	d.breakers = newBreakers()
	v := &fakeVerifier{grantClaims: childGrant}
	d.verifier = v
	child := holdKey{"tse", "read", lib.SubmitKindChild, "task-1"}
	adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-ok", interactiveClaims, clusterParams)}, snap, prof, child, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused || !strings.Contains(ref.detail, "interactive") {
		t.Fatalf("refusal %+v, err %v; want the interactive claim refused", ref, err)
	}
	if adm.claims.any() {
		t.Errorf("a refused child handed on claims %+v", adm.claims)
	}
	if n := len(v.callList()); n != 0 {
		t.Errorf("the verifier was asked %d times; want the child refused before it", n)
	}
	// A child claiming only its requester is asked about and admitted with it.
	d.verifier = &fakeVerifier{grantClaims: map[string]capability.RunClaims{"cap-ok": {Requester: &testRequester}}}
	adm, ref, err = d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-ok", `"requester":`+requesterJSON, clusterParams)}, snap, prof, child, time.Now())
	if err != nil || ref != nil || adm.claims.interactive || adm.claims.requester == nil {
		t.Fatalf("requester-only child: claims %+v, refusal %+v, err %v", adm.claims, ref, err)
	}
	// The interactive claims on a top task go to the verifier, which permits them.
	d.verifier = v
	top := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
	adm, ref, err = d.admit(context.Background(), quietLog(), &envDelivery{env: claimedEnv(t, "tse", "task-1", "cap-ok", interactiveClaims, clusterParams)}, snap, prof, top, time.Now())
	if err != nil || ref != nil || !adm.claims.interactive {
		t.Fatalf("top task: claims %+v, refusal %+v, err %v", adm.claims, ref, err)
	}

	w, _, _, b := claimsRun(t, &fakeVerifier{grantClaims: childGrant}, "read", lib.SubmitKindChild, interactiveClaims, clusterParams)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateRejected || !hasReason(ts, ReasonVerifierRefused) {
		t.Fatalf("terminal %+v; want rejected %s", ts, ReasonVerifierRefused)
	}
	if n := w.offerCount(); n != 0 || len(confirmsOf(w)) != 0 {
		t.Errorf("a child claiming interactive was offered (%d) or confirmed", n)
	}
}
