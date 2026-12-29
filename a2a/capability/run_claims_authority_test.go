package capability

import (
	"context"
	"encoding/json"
	"strings"
	"sync"
	"testing"
)

const (
	authRequester    = `{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`
	authScheduledRun = `{"origin":"user","schedule":"kubeagents-system/daily-report"}`
	authGrants       = `"grants":{"capability":{"key":"root.t","revision":1}}`
	// authGatewayRequester is the requester the gateway's ingress writes at
	// the block's top level today (gateway.AuthorityRequester), another shape
	// from the run claim's, which lives under runClaims.
	authGatewayRequester = `"requester":{"principal":"slack:U1","backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef","verifiedBy":"slack-signature"}`
)

// rc wraps run claims in the authority block's runClaims object.
func rc(inner string) string { return `{"runClaims":{` + inner + `}}` }

// RunClaimsFromAuthority reads the block's requester, interactive and
// scheduledRun, and a block naming none reads as none.
func TestRunClaimsFromAuthorityReadsTheClaims(t *testing.T) {
	for name, tc := range map[string]struct {
		raw  string
		want RunClaims
	}{
		"absent block":           {"", RunClaims{}},
		"null block":             {`null`, RunClaims{}},
		"no claims":              {`{` + authGrants + `,"trigger":null}`, RunClaims{}},
		"null runClaims":         {`{` + authGrants + `,"runClaims":null}`, RunClaims{}},
		"empty runClaims":        {`{"runClaims":{}}`, RunClaims{}},
		"gateway requester only": {`{` + authGrants + `,` + authGatewayRequester + `,"trigger":null}`, RunClaims{}},
		"requester":              {`{` + authGrants + `,` + authGatewayRequester + `,"runClaims":{"requester":` + authRequester + `}}`, RunClaims{Requester: ptr(testRequester)}},
		"interactive":            {rc(`"requester":` + authRequester + `,"interactive":true`), RunClaims{Requester: ptr(testRequester), Interactive: true}},
		"interactive false":      {rc(`"interactive":false`), RunClaims{}},
		"scheduled run":          {rc(`"scheduledRun":` + authScheduledRun), RunClaims{ScheduledRun: ptr(testScheduledRun)}},
		"null object claims":     {rc(`"requester":null,"scheduledRun":null`), RunClaims{}},
		"all three, keys mixed":  {`{"runClaims":{"scheduledRun":` + authScheduledRun + `,"interactive":true,"requester":` + authRequester + `},` + authGrants + `}`, RunClaims{Requester: ptr(testRequester), Interactive: true, ScheduledRun: ptr(testScheduledRun)}},
	} {
		got, err := RunClaimsFromAuthority(json.RawMessage(tc.raw))
		if err != nil {
			t.Errorf("%s: %v", name, err)
			continue
		}
		if !got.Requester.equal(tc.want.Requester) || got.Interactive != tc.want.Interactive || !got.ScheduledRun.equal(tc.want.ScheduledRun) {
			t.Errorf("%s: got %+v, want %+v", name, got, tc.want)
		}
	}
}

// Anything malformed is an error, never read as none.
func TestRunClaimsFromAuthorityIsStrict(t *testing.T) {
	for name, raw := range map[string]string{
		"not an object":                     `[]`,
		"trailing data":                     rc(`"interactive":true`) + ` {}`,
		"trailing data after null":          `null {}`,
		"truncated":                         `{"runClaims":{"interactive":true}`,
		"malformed requester":               rc(`"requester":{"backend":"slack","subject":"alice"}`),
		"requester bad backend":             rc(`"requester":{"backend":"a.b","subject":"hmac:0123456789abcdef0123456789abcdef"}`),
		"requester missing subject":         rc(`"requester":{"backend":"slack"}`),
		"requester unknown key":             rc(`"requester":{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef","tier":"write"}`),
		"requester not an object":           rc(`"requester":"slack"`),
		"requester key twice":               rc(`"requester":{"backend":"slack","backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`),
		"requester key case twin":           rc(`"requester":{"Backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`),
		"null inside requester":             rc(`"requester":{"backend":"slack","subject":null}`),
		"null inside scheduled run":         rc(`"scheduledRun":{"origin":null,"schedule":"kubeagents-system/daily-report"}`),
		"malformed scheduled run":           rc(`"scheduledRun":{"origin":"builtin","schedule":"kubeagents-system/daily-report"}`),
		"scheduled run bad name":            rc(`"scheduledRun":{"origin":"user","schedule":"daily-report"}`),
		"interactive a string":              rc(`"interactive":"true"`),
		"interactive a number":              rc(`"interactive":1`),
		"interactive null":                  rc(`"interactive":null`),
		"interactive an object":             rc(`"interactive":{}`),
		"interactive twice":                 rc(`"interactive":false,"interactive":true`),
		"requester twice":                   rc(`"requester":` + authRequester + `,"requester":` + authRequester),
		"scheduled run twice":               rc(`"scheduledRun":null,"scheduledRun":` + authScheduledRun),
		"interactive case twin":             rc(`"Interactive":true`),
		"requester case twin":               rc(`"REQUESTER":` + authRequester),
		"scheduled run case twin":           rc(`"scheduledrun":` + authScheduledRun),
		"a twin beside the key":             rc(`"interactive":false,"INTERACTIVE":true`),
		"runClaims not an object":           `{"runClaims":[]}`,
		"runClaims a string":                `{"runClaims":"x"}`,
		"runClaims twice":                   `{"runClaims":{},"runClaims":{}}`,
		"runClaims case twin":               `{"RunClaims":{}}`,
		"runClaims unknown key":             rc(`"tier":"write"`),
		"runClaims gateway requester shape": rc(authGatewayRequester),
	} {
		got, err := RunClaimsFromAuthority(json.RawMessage(raw))
		if err == nil {
			t.Errorf("%s: read as %+v, want an error", name, got)
		}
		if got.Requester != nil || got.Interactive || got.ScheduledRun != nil {
			t.Errorf("%s: an error returned claims %+v", name, got)
		}
	}
}

// CheckProfileRunClaims puts the claims on the request and says whether the
// verifier checked them: this verifier does, on every profile.run it allows
// but a request naming none against a grant binding some (the downgrade).
func TestCheckProfileRunClaimsReportsTheVerifierChecked(t *testing.T) {
	s := newStore()
	ref := s.write(t, rootKey(t, gwTask), interactiveGrant())
	nc := serveVerifier(t, s)
	c := clientAs(t, nc, podA)
	ctx := context.Background()
	checked, err := c.CheckProfileRunClaims(ctx, ref, "tse", TierRead, targetInScope, nil, RunClaims{Requester: ptr(testRequester), Interactive: true})
	if err != nil || !checked {
		t.Fatalf("the grant's own claims: checked %v, err %v; want permitted and checked", checked, err)
	}
	checked, err = c.CheckProfileRunClaims(ctx, ref, "tse", TierRead, targetInScope, nil, RunClaims{Requester: ptr(testRequester)})
	if checked || err == nil || !strings.Contains(Reason(err), "interactive claim is not the grant's") {
		t.Fatalf("interactive dropped: checked %v, err %v; want refused, not checked", checked, err)
	}
	// No claims at all against the interactive grant: the downgrade
	// permits it, unchecked, so the caller mints none.
	checked, err = c.CheckProfileRunClaims(ctx, ref, "tse", TierRead, targetInScope, nil, RunClaims{})
	if err != nil || checked {
		t.Fatalf("no claims: checked %v, err %v; want permitted, not checked", checked, err)
	}
	if err := c.CheckProfileRun(ctx, ref, "tse", TierRead, targetInScope, nil); err != nil {
		t.Fatalf("CheckProfileRun names no claims and should be permitted, unchecked: %v", err)
	}
}

// An older verifier permits without RunClaimsChecked: the client says the
// claims went unchecked, and the request still carried them.
func TestCheckProfileRunClaimsReportsAnOlderVerifierUnchecked(t *testing.T) {
	nc := runServer(t)
	var mu sync.Mutex
	var asked []Request
	answeringVerifier(t, nc, func(req Request) []Response {
		mu.Lock()
		defer mu.Unlock()
		asked = append(asked, req)
		return []Response{{Allowed: true, RequestID: req.RequestID}}
	})
	c := clientAs(t, nc, podB)
	checked, err := c.CheckProfileRunClaims(context.Background(), Ref{Key: "root.task-x", Revision: 1}, "tse", TierRead, "project/P", nil,
		RunClaims{Requester: ptr(testRequester), Interactive: true, ScheduledRun: ptr(testScheduledRun)})
	if err != nil || checked {
		t.Fatalf("checked %v, err %v; want permitted and unchecked", checked, err)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(asked) != 1 || !asked[0].Requester.equal(ptr(testRequester)) || !asked[0].Interactive || !asked[0].ScheduledRun.equal(ptr(testScheduledRun)) {
		t.Errorf("the verifier was asked %+v; want the claims on the request", asked)
	}
}
