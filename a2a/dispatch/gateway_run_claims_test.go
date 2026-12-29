package dispatch

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// gatewayEnv is a submission whose authority block is the gateway's own
// render (gateway.BuildAuthority, then Render), carrying claims as the
// gateway's mint sets them (#5624, Track 7 piece 2b); nil for none.
func gatewayEnv(t *testing.T, capKey string, claims *gateway.AuthorityRunClaims) *lib.Envelope {
	t.Helper()
	env := submissionEnv(t, "tse", "task-1", capKey, clusterParams)
	auth := gateway.BuildAuthority(gateway.NewPseudonymizer([]byte("salt")), func(string) string { return "" },
		"test:bnaylor", "slack", "U1001", "slack-member", "slack:C1/1", "group", []string{"U1001"}, true)
	auth.RunClaims = claims
	env.Authority = auth.Render(&capability.Ref{Key: capKey, Revision: 1})
	return env
}

// What the gateway renders is what admission reads: a human turn's root,
// claiming its requester and interactive, is asked about and handed on with
// both; a child below it, claiming the requester alone, is admitted with
// that; and a child the gateway had wrongly minted interactive is refused
// before the verifier, end to end through the dispatcher's run.
func TestTheGatewaysRenderedRunClaimsRoundTripThroughAdmission(t *testing.T) {
	root := &gateway.AuthorityRunClaims{Requester: &testRequester, Interactive: true}
	grant := map[string]capability.RunClaims{"cap-ok": {Requester: &testRequester, Interactive: true}}

	d, _, snap, prof, top := triggerAdmission(t)
	v := &fakeVerifier{grantClaims: grant}
	d.verifier = v
	adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: gatewayEnv(t, "cap-ok", root)}, snap, prof, top, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("root: refusal %+v, err %v", ref, err)
	}
	if got := v.claimList(); len(got) != 1 || !sameRunClaims(got[0], grant["cap-ok"]) {
		t.Fatalf("verifier asked with %+v; want %+v", got, grant["cap-ok"])
	}
	if adm.claims.requester == nil || *adm.claims.requester != (taskcred.Requester{Backend: testRequester.Backend, Subject: testRequester.Subject}) || !adm.claims.interactive {
		t.Fatalf("root handed on %+v; want the requester and interactive", adm.claims)
	}

	// The gateway's unarmed block: no claims asked about, none handed on.
	d2, v2, snap2, prof2, top2 := triggerAdmission(t)
	adm2, ref2, err := d2.admit(context.Background(), quietLog(), &envDelivery{env: gatewayEnv(t, "cap-a", nil)}, snap2, prof2, top2, time.Now())
	if err != nil || ref2 != nil || adm2.claims.any() {
		t.Fatalf("unarmed: claims %+v, refusal %+v, err %v", adm2.claims, ref2, err)
	}
	if got := v2.claimList(); len(got) != 1 || !sameRunClaims(got[0], capability.RunClaims{}) {
		t.Fatalf("unarmed: verifier asked with %+v; want none", got)
	}

	// A child's admission reads the breakers, as a dispatcher's does.
	d = bareDispatcher()
	d.breakers = newBreakers()
	child := holdKey{"tse", "read", lib.SubmitKindChild, "task-1"}
	d.verifier = &fakeVerifier{grantClaims: map[string]capability.RunClaims{"cap-ok": {Requester: &testRequester}}}
	adm, ref, err = d.admit(context.Background(), quietLog(), &envDelivery{env: gatewayEnv(t, "cap-ok", &gateway.AuthorityRunClaims{Requester: &testRequester})}, snap, prof, child, time.Now())
	if err != nil || ref != nil || adm.claims.interactive || adm.claims.requester == nil {
		t.Fatalf("child: claims %+v, refusal %+v, err %v", adm.claims, ref, err)
	}

	v3 := &fakeVerifier{grantClaims: grant}
	d.verifier = v3
	_, ref, err = d.admit(context.Background(), quietLog(), &envDelivery{env: gatewayEnv(t, "cap-ok", root)}, snap, prof, child, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused || !strings.Contains(ref.detail, "interactive") {
		t.Fatalf("interactive child: refusal %+v, err %v; want refused", ref, err)
	}
	if n := len(v3.callList()); n != 0 {
		t.Fatalf("the verifier was asked %d times about an interactive child", n)
	}

	// End to end: the same child, published on a child subject, is rejected
	// and never offered.
	b := newBus(t, "tse-1")
	b.ensure("tse", 2, 0, "read", "unattended")
	w := b.worker("tse", "read", "tse-1", answerAccept, time.Second)
	ti := oneProfile("tse", 2)
	ti.update(func(c *lib.DispatchConfig) { c.Profiles[0] = testProfile("tse", 2, "read", "unattended") })
	ti.pool.Set("tse", "read", "tse-1")
	ti.pool.SetUID("tse", "read", "tse-1", "uid-tse-1")
	kp, _ := signingKey(t)
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{grantClaims: grant}, nil)
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindChild, "task-1"), gatewayEnv(t, "cap-ok", root)); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateRejected || !hasReason(ts, ReasonVerifierRefused) {
		t.Fatalf("terminal %+v; want rejected %s", ts, ReasonVerifierRefused)
	}
	if n := w.offerCount(); n != 0 || len(confirmsOf(w)) != 0 {
		t.Errorf("an interactive child was offered (%d) or confirmed", n)
	}
}
