package taskgate

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

// operatorTierPermissionsFixture is the operator's render of tier-permissions.json, which
// k8s-operator's TestTheTiersFileIsUnchangedByPermissions compares byte for byte.
var operatorTierPermissionsFixture = filepath.Join("..", "..", "agents", "platform", "scripts", "testdata", "operator-tier-permissions.json")

// malformedTierPermissionsFixture lists inputs both readers must refuse, each a "json"
// text or "base64" bytes.
var malformedTierPermissionsFixture = filepath.Join("..", "..", "agents", "platform", "scripts", "testdata", "malformed-tier-permissions.json")

// testTierFile is a tier-permissions.json with testTier narrowed to reading pods (and
// their logs) in the core group, plus a "locked" tier rendered deny-all.
const testTierFile = `{"tiers":[
 {"name":"locked","hash":"sha256:00","error":"over the size budget","kubernetes":{"rules":[]}},
 {"name":"read","hash":"sha256:11","kubernetes":{"rules":[
  {"apiGroups":[""],"resources":["pods","pods/log"],"verbs":["get","list"]},
  {"apiGroups":["apps"],"resources":["deployments"],"resourceNames":["web"],"verbs":["get"]},
  {"apiGroups":[""],"resources":["events"],"verbs":["watch"]}
 ]}}
]}`

// tierTable is a TierPermissions holding raw, which must parse.
func tierTable(t *testing.T, raw string) *TierPermissions {
	t.Helper()
	entries, err := parseTierPermissions([]byte(raw))
	if err != nil {
		t.Fatal(err)
	}
	tiers := &TierPermissions{}
	tiers.cur.Store(&tierSnapshot{entries: entries})
	return tiers
}

// tierGate is a gate for testWorker at testTier with tiers as its tier table, and a
// credential for it.
func tierGate(t *testing.T, tiers *TierPermissions) (func(k8sapiproxy.AuthorizeAttributes) error, string) {
	t.Helper()
	kp, pub := newTestKey(t)
	hook := New(Config{Identities: testIdentities(), SigningKeys: []string{pub}, MaxLifetime: testLifetime,
		PlatformNamespace: testPlatformNamespace, TierPermissions: tiers}, slog.New(slog.DiscardHandler), nil)
	return hook, mintTest(t, kp, testClaims())
}

// tierAttrs is a request with method for target (a path with its query), classified as
// the proxy's handler classifies it.
func tierAttrs(method, target, credential string) k8sapiproxy.AuthorizeAttributes {
	attrs := testAttrsFor("/", testWorker, testClusterID, testExtra(), credential)
	attrs.Request = httptest.NewRequest(method, "/clusters/"+testClusterID+target, nil)
	attrs.Request.Header.Add(CredentialHeader, credential)
	info, err := k8sapiproxy.NewRequestInfoFactory().NewRequestInfo(httptest.NewRequest(method, target, nil))
	if err != nil {
		panic(err)
	}
	attrs.RequestInfo = info
	return attrs
}

// tierRequests are requests a worker may make, read and dry-run write, each of which
// today's gate admits.
var tierRequests = []struct{ method, target string }{
	{http.MethodGet, "/api/v1/namespaces/default/pods"},
	{http.MethodGet, "/api/v1/namespaces/default/pods/web-0"},
	{http.MethodGet, "/api/v1/namespaces/default/pods/web-0/log"},
	{http.MethodGet, "/api/v1/namespaces/default/pods?watch=true"},
	{http.MethodGet, "/apis/apps/v1/namespaces/default/deployments/web"},
	{http.MethodGet, "/apis/apps/v1/namespaces/default/deployments/api"},
	{http.MethodGet, "/api/v1/namespaces/default/configmaps"},
	{http.MethodPost, "/api/v1/namespaces/default/pods?dryRun=All"},
	{http.MethodPatch, "/apis/apps/v1/namespaces/default/deployments/web?dryRun=All"},
	{http.MethodGet, "/api"},
	{http.MethodGet, "/apis/apps/v1"},
	{http.MethodGet, "/version"},
}

// A tier the file doesn't list is decided exactly as without the rule: the same
// outcome for every request, and the same refusal text where there is one.
func TestATierTheTableDoesNotListIsUnchanged(t *testing.T) {
	other := strings.ReplaceAll(testTierFile, `"name":"read"`, `"name":"oncall"`)
	for _, tc := range tierRequests {
		name := tc.method + " " + tc.target
		baseHook, baseCredential := tierGate(t, nil)
		want := baseHook(tierAttrs(tc.method, tc.target, baseCredential))
		for label, tiers := range map[string]*TierPermissions{
			"an empty table":         tierTable(t, `{"tiers":[]}`),
			"a table of other tiers": tierTable(t, other),
			"the zero table":         {},
		} {
			hook, credential := tierGate(t, tiers)
			got := hook(tierAttrs(tc.method, tc.target, credential))
			if fmt.Sprint(got) != fmt.Sprint(want) {
				t.Errorf("%s with %s = %v, want %v as without the rule", name, label, got, want)
			}
		}
	}
}

// A listed tier's requests pass only where one of its rules covers them. A dry-run write
// that today's gate passes on to the proxy's read-only-dry-run policy is narrowed away,
// since the tier's verbs are reads.
func TestATiersRulesNarrowItsRequests(t *testing.T) {
	hook, credential := tierGate(t, tierTable(t, testTierFile))
	for _, tc := range []struct {
		method, target string
		allowed        bool
	}{
		{http.MethodGet, "/api/v1/namespaces/default/pods", true},
		{http.MethodGet, "/api/v1/namespaces/default/pods/web-0", true},
		{http.MethodGet, "/api/v1/namespaces/default/pods/web-0/log", true},
		{http.MethodHead, "/api/v1/namespaces/default/pods/web-0", true},
		{http.MethodGet, "/apis/apps/v1/namespaces/default/deployments/web", true},
		// Discovery isn't a resource request: the proxy's policy decides it.
		{http.MethodGet, "/api", true},
		{http.MethodGet, "/apis/apps/v1", true},
		{http.MethodGet, "/version", true},

		{http.MethodGet, "/api/v1/namespaces/default/pods?watch=true", false},          // watch isn't in the rule
		{http.MethodGet, "/apis/apps/v1/namespaces/default/deployments/api", false},    // not the named object
		{http.MethodGet, "/apis/apps/v1/namespaces/default/deployments", false},        // a list names no object
		{http.MethodGet, "/api/v1/namespaces/default/configmaps", false},               // another resource
		{http.MethodGet, "/apis/apps/v1/namespaces/default/replicasets", false},        // another resource
		{http.MethodGet, "/api/v1/namespaces/default/pods/web-0/status", false},        // another subresource
		{http.MethodGet, "/apis/example.com/v1/namespaces/default/pods", false},        // pods in another group
		{http.MethodGet, "/api/v1/namespaces/default/Pods", false},                     // compared exactly
		{http.MethodPost, "/api/v1/namespaces/default/pods?dryRun=All", false},         // a dry-run create
		{http.MethodPatch, "/api/v1/namespaces/default/pods/web-0?dryRun=All", false},  // a dry-run patch
		{http.MethodDelete, "/api/v1/namespaces/default/pods/web-0?dryRun=All", false}, // a dry-run delete
		{http.MethodGet, "/api/v1/watch/namespaces/default/events", true},
		{http.MethodDelete, "/api/v1/watch/namespaces/default/pods", false},   // classified watch
		{http.MethodDelete, "/api/v1/watch/namespaces/default/events", false}, // classified watch, a watch rule
	} {
		err := hook(tierAttrs(tc.method, tc.target, credential))
		if tc.allowed {
			if err != nil {
				t.Errorf("%s %s = %v, want admitted", tc.method, tc.target, err)
			}
			continue
		}
		assertTierRefused(t, err, credential)
	}
}

// A tier rendered deny-all refuses every request, discovery included, with a message that
// points at the condition. Other tiers are untouched.
func TestATierRenderedDenyAllRefusesEverything(t *testing.T) {
	kp, pub := newTestKey(t)
	identities := map[string]Identity{testWorker: {Profile: testProfile, Tier: "locked"}}
	hook := New(Config{Identities: identities, SigningKeys: []string{pub}, MaxLifetime: testLifetime,
		PlatformNamespace: testPlatformNamespace, TierPermissions: tierTable(t, testTierFile)}, slog.New(slog.DiscardHandler), nil)
	claims := testClaims()
	claims.Tier = "locked"
	credential := mintTest(t, kp, claims)
	for _, tc := range tierRequests {
		err := hook(tierAttrs(tc.method, tc.target, credential))
		assertTierRefused(t, err, credential)
		var authz *k8sapiproxy.AuthorizeError
		if errors.As(err, &authz) && !strings.Contains(authz.Message, "TierPermissionsRendered") {
			t.Errorf("deny-all message %q doesn't name the condition", authz.Message)
		}
	}
}

// A file that exists but has never loaded refuses every worker request: the gate can't
// tell which tiers are narrowed. A caller that isn't a worker is untouched.
func TestAnUnreadableTierTableRefusesEveryWorker(t *testing.T) {
	tiers := &TierPermissions{}
	tiers.cur.Store(&tierSnapshot{unreadable: true})
	hook, credential := tierGate(t, tiers)
	for _, tc := range tierRequests {
		assertTierRefused(t, hook(tierAttrs(tc.method, tc.target, credential)), credential)
	}
	attrs := tierAttrs(http.MethodGet, testPodsPath, "")
	attrs.Caller = &k8sapiproxy.CallerIdentity{Username: testNonWorker}
	if err := hook(attrs); err != nil {
		t.Errorf("a non-worker with an unreadable tier table = %v, want passed", err)
	}
}

// The reloader follows the file: missing narrows nothing, a good file loads, a bad one
// keeps the last good table (or, with none, refuses every worker), and a file that goes
// away after being there is logged once and narrows nothing.
func TestTheTierTableFollowsItsFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "tier-permissions.json")
	var logs bytes.Buffer
	f := NewFileTierPermissions(path, 0, slog.New(slog.NewJSONHandler(&logs, nil)))
	state := func() *tierSnapshot { return f.Live().snapshot() }
	write := func(raw string) {
		t.Helper()
		// A new file each time, as a ConfigMap volume swaps its symlink.
		tmp := path + ".tmp"
		if err := os.WriteFile(tmp, []byte(raw), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmp, path); err != nil {
			t.Fatal(err)
		}
		f.check()
	}

	if s := state(); s.unreadable || len(s.entries) != 0 {
		t.Fatalf("missing at startup = %+v, want an empty table", s)
	}
	write("{not json")
	if !state().unreadable {
		t.Fatal("a bad file with nothing loaded yet should refuse every worker")
	}
	write(testTierFile)
	if s := state(); s.unreadable || len(s.entries) != 2 {
		t.Fatalf("after a good file = %+v, want its two tiers", s)
	}
	write(strings.Replace(testTierFile, `"hash":"sha256:11"`, `"hash":"sha256:11","namespaces":["x"]`, 1))
	if s := state(); s.unreadable || len(s.entries) != 2 {
		t.Fatalf("after a file with an unknown field = %+v, want the last good table kept", s)
	}
	if !strings.Contains(logs.String(), tierPermissionsFailedMessage) {
		t.Errorf("a bad file wasn't logged: %s", logs.String())
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	f.check()
	f.check()
	if s := state(); s.unreadable || len(s.entries) != 0 {
		t.Fatalf("after the file went = %+v, want an empty table", s)
	}
	if n := strings.Count(logs.String(), tierPermissionsRemovedMessage); n != 1 {
		t.Errorf("the file going was logged %d times, want once: %s", n, logs.String())
	}
	write(testTierFile)
	if s := state(); len(s.entries) != 2 {
		t.Fatalf("after the file came back = %+v, want its two tiers", s)
	}
}

// Every input of the shared fixture is refused; the broker's test_tier_permissions.py
// reads the same inputs and refuses each too, so the two readers agree on all of them.
func TestTheTierTableIsReadStrictly(t *testing.T) {
	data, err := os.ReadFile(malformedTierPermissionsFixture)
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Why    string  `json:"why"`
		JSON   *string `json:"json"`
		Base64 []byte  `json:"base64"`
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) < 40 {
		t.Fatalf("%d cases in the fixture, want the full set", len(cases))
	}
	for _, c := range cases {
		raw := c.Base64
		if c.JSON != nil {
			raw = []byte(*c.JSON)
		}
		if _, err := parseTierPermissions(raw); err == nil {
			t.Errorf("%s: parsed, want refused", c.Why)
		}
	}
}

func TestEveryFieldOfTheOperatorsShapeParses(t *testing.T) {
	raw := `{"tiers":[{"name":"a","hash":"h","error":"e","kubernetes":{"rules":[{"apiGroups":[""],` +
		`"resources":["pods"],"resourceNames":["web"],"verbs":["get"]}]}},{"name":"b"}]} ` + "\n"
	entries, err := parseTierPermissions([]byte(raw))
	if err != nil || len(entries) != 2 {
		t.Fatalf("entries = %v, err = %v; want tiers a and b", entries, err)
	}
}

// The operator's render parses here: the contract #9366 fixed holds on this side.
func TestTheOperatorsTierPermissionsFileParses(t *testing.T) {
	raw, err := os.ReadFile(operatorTierPermissionsFixture)
	if err != nil {
		t.Fatal(err)
	}
	entries, err := parseTierPermissions(raw)
	if err != nil {
		t.Fatalf("the operator's tier-permissions.json doesn't parse: %v", err)
	}
	sre, ok := entries["sre"]
	if !ok || len(sre.Kubernetes.Rules) != 2 || !strings.HasPrefix(sre.Hash, "sha256:") {
		t.Fatalf("sre = %+v, want two rules and a hash", sre)
	}
}

// assertTierRefused checks err is the tier rule's refusal, with a bounded detail and no
// part of the credential in it or its message.
func assertTierRefused(t *testing.T, err error, credential string) {
	t.Helper()
	var authz *k8sapiproxy.AuthorizeError
	if !errors.As(err, &authz) || authz == nil {
		t.Fatalf("err = %v, want a refusal wrapping an AuthorizeError", err)
	}
	if authz.Reason != ReasonTierPermissions {
		t.Errorf("reason = %q, want %q (detail: %v)", authz.Reason, ReasonTierPermissions, err)
	}
	if len(err.Error()) > detailLimit {
		t.Errorf("detail is %d bytes, want at most %d", len(err.Error()), detailLimit)
	}
	assertNoCredentialText(t, err.Error(), credential)
	assertNoCredentialText(t, authz.Message, credential)
}

// A reload reports the tiers whose entry it changed (added, removed or edited), and all of
// them when the file turns unreadable or readable again: the binary closes those tiers'
// workers' streams with it.
func TestATierReloadReportsWhatItChanged(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "tier-permissions.json")
	f := NewFileTierPermissions(path, 0, slog.New(slog.DiscardHandler))
	type report struct {
		tiers string
		all   bool
	}
	var got []report
	f.OnChange(func(tiers map[string]struct{}, all bool) {
		names := slices.Sorted(maps.Keys(tiers))
		got = append(got, report{strings.Join(names, ","), all})
	})
	write := func(raw string) {
		t.Helper()
		tmp := path + ".tmp"
		if err := os.WriteFile(tmp, []byte(raw), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmp, path); err != nil {
			t.Fatal(err)
		}
		f.check()
	}
	entry := func(name, resource string) string {
		return `{"name":"` + name + `","hash":"h","kubernetes":{"rules":[{"apiGroups":[""],"resources":["` + resource + `"],"verbs":["get"]}]}}`
	}
	write(`{"tiers":[` + entry("a", "pods") + `,` + entry("b", "pods") + `]}`)
	write(`{"tiers":[` + entry("a", "pods") + `,` + entry("b", "events") + `,` + entry("c", "pods") + `]}`)
	write(`{"tiers":[` + entry("b", "events") + `,` + entry("c", "pods") + `]}`)
	write(`{"tiers":[` + entry("b", "events") + `,` + entry("c", "pods") + `]} `) // same table, other bytes
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	f.check()
	write("{bad")
	want := []report{{"a,b", false}, {"b,c", false}, {"a", false}, {"b,c", false}, {"", true}}
	if !slices.Equal(got, want) {
		t.Errorf("reports = %+v, want %+v", got, want)
	}
}
