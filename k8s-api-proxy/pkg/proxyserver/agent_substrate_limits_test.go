package proxyserver

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	// One list per namespace: requests for different paths never share a fetch, so each
	// one the proxy admits reaches the upstream.
	substrateHeldPathFormat = "/api/v1/namespaces/held-%d/pods"
	substrateServedPathA    = "/api/v1/namespaces/served-a/pods"
	substrateServedPathB    = "/api/v1/namespaces/served-b/pods"
	substrateRefusedPath    = "/api/v1/namespaces/refused/pods"
	substrateRecreatedPath  = "/api/v1/namespaces/recreated/pods"
	substrateAfterPath      = "/api/v1/namespaces/after/pods"
	// The UID of an actor recreated under the name of the one with substrateUIDA1.
	substrateUIDA1Recreated = "7d3e5c1a-2b4f-4a6d-8c9e-1f0a2b3c4d5e"
	// The actors served while another is at its limit.
	substrateServedActors = 2
	// How many actors at the in-flight limit the example's README says fill the shared cap.
	substrateActorsToFillCap = 3
	substrateAuditReasonKey  = "rejection_reason"
	// What the per-caller answer says and the shared cap's does not.
	substrateCallerAnswer = "this caller"
)

// awaitSubstrateArrivals waits until n requests are held at the upstream.
func awaitSubstrateArrivals(t *testing.T, hold *substrateHold, n int, what string) {
	t.Helper()
	timeout := time.After(substrateArrivalTimeout)
	for i := range n {
		select {
		case <-hold.arrived:
		case <-timeout:
			t.Fatalf("%s: %d of %d requests reached the upstream", what, i, n)
		}
	}
}

// With the example's --max-in-flight-per-caller, the limit is counted under the name the
// token gives the actor, not under where the request came from. Every request here has
// the one remote address httptest gives a request, as every actor's has the egress
// gateway's. An actor holding its limit is refused its next request with the per-caller
// answer, and an actor recreated under its name, with another UID, is refused with it;
// another actor of its atespace and the actor of that name in another atespace are served
// meanwhile.
func TestAgentSubstrateActorAtItsLimitLeavesOtherActorsServed(t *testing.T) {
	p := newSubstrateProxy(t)
	limit := p.maxInFlightPerCaller
	if limit <= 0 || limit+substrateServedActors > p.maxInFlight {
		t.Fatalf("--%s=%d with --max-in-flight=%d, want a limit that leaves %d shared slots to other actors",
			maxInFlightPerCallerFlag, limit, p.maxInFlight, substrateServedActors)
	}
	if p.maxLongRunningPerCaller <= 0 {
		t.Fatalf("--%s=%d, want the example to limit an actor's long-running requests", maxLongRunningPerCallerFlag, p.maxLongRunningPerCaller)
	}
	// The example's README: one actor holds at most a third of the shared cap, and three
	// actors at the limit fill it.
	if limit*substrateActorsToFillCap != p.maxInFlight {
		t.Errorf("--%s=%d and --max-in-flight=%d, want %d actors at the limit to fill the shared cap, as %s says",
			maxInFlightPerCallerFlag, limit, p.maxInFlight, substrateActorsToFillCap, agentSubstrateReadme)
	}
	noisy := p.actorToken(p.teamA, substrateAgent1, substrateUIDA1)
	noisyName := substrateActorSub + p.teamA + "/" + substrateAgent1

	hold := &substrateHold{arrived: make(chan struct{}, p.maxInFlight), release: make(chan struct{})}
	p.up.hold.Store(hold)
	release := sync.OnceFunc(func() { close(hold.release) })
	var inFlight sync.WaitGroup
	defer inFlight.Wait()
	defer release()

	held := make([]*httptest.ResponseRecorder, limit)
	for i := range held {
		inFlight.Go(func() { held[i] = p.get(fmt.Sprintf(substrateHeldPathFormat, i), noisy) })
	}
	awaitSubstrateArrivals(t, hold, limit, "the actor's requests up to its limit")

	refused := []struct {
		name, path, token string
	}{
		{"the actor at its limit", substrateRefusedPath, noisy},
		{"an actor recreated under its name", substrateRecreatedPath, p.actorToken(p.teamA, substrateAgent1, substrateUIDA1Recreated)},
	}
	for _, tc := range refused {
		rec := p.get(tc.path, tc.token)
		if rec.Code != http.StatusTooManyRequests || rec.Header().Get(testRetryAfter) == "" || !strings.Contains(rec.Body.String(), substrateCallerAnswer) {
			t.Fatalf("%s: code = %d, Retry-After = %q, body = %s; want 429 with the header and the per-caller answer",
				tc.name, rec.Code, rec.Header().Get(testRetryAfter), rec.Body.String())
		}
	}
	if got := p.up.calls.Load(); int(got) != limit {
		t.Errorf("upstream calls = %d, want %d: a refused request is not forwarded", got, limit)
	}
	records := p.auditRecords(noisyName)
	if len(records) != len(refused) {
		t.Fatalf("audit records for %s = %d, want one for each refused request: %v", noisyName, len(records), records)
	}
	for _, record := range records {
		if record[testAuditKeyOutcome] != string(k8sapiproxy.OutcomeThrottled) || record[substrateAuditReasonKey] != string(k8sapiproxy.ReasonCallerInFlightLimit) {
			t.Errorf("audit record: outcome = %v, %s = %v; want %s and %s", record[testAuditKeyOutcome], substrateAuditReasonKey,
				record[substrateAuditReasonKey], k8sapiproxy.OutcomeThrottled, k8sapiproxy.ReasonCallerInFlightLimit)
		}
	}

	// Admitted while the first actor still holds its limit: each reaches the upstream.
	served := []struct {
		name, path, token string
		rec               *httptest.ResponseRecorder
	}{
		{name: "another actor of the atespace", path: substrateServedPathA, token: p.actorToken(p.teamA, substrateAgent2, substrateUIDA2)},
		{name: "the actor of that name in another atespace", path: substrateServedPathB, token: p.actorToken(p.teamB, substrateAgent1, substrateUIDB1)},
	}
	if len(served) != substrateServedActors {
		t.Fatalf("the test serves %d actors, want %d", len(served), substrateServedActors)
	}
	for i := range served {
		inFlight.Go(func() { served[i].rec = p.get(served[i].path, served[i].token) })
	}
	awaitSubstrateArrivals(t, hold, len(served), "the other actors' requests")

	release()
	inFlight.Wait()
	p.up.hold.Store(nil)
	for i, rec := range held {
		if rec.Code != http.StatusOK {
			t.Errorf("held request %d: code = %d, want 200; body = %s", i, rec.Code, rec.Body.String())
		}
	}
	for _, other := range served {
		if other.rec.Code != http.StatusOK {
			t.Errorf("%s: code = %d, want 200; body = %s", other.name, other.rec.Code, other.rec.Body.String())
		}
	}
	if rec := p.get(substrateAfterPath, noisy); rec.Code != http.StatusOK {
		t.Errorf("the actor after its requests finished: code = %d, want 200; body = %s", rec.Code, rec.Body.String())
	}
}
