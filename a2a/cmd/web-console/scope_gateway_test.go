package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// noHermes points the console at a Hermes that fails the test if asked:
// on the A2A gateway nothing goes to the agent API door (#9348).
func noHermes(t *testing.T, srv *server) {
	t.Helper()
	h := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		t.Errorf("the console asked Hermes %s %s on the A2A gateway", r.Method, r.URL.Path)
	}))
	t.Cleanup(h.Close)
	srv.cfg.HermesURL = h.URL
}

// gatewayServer is a console with the door on, a route that answers with
// answer, and the login token check on, so a request's token reaches the
// ask.
func gatewayServer(t *testing.T, answer func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer) *server {
	t.Helper()
	_, srv := setupServer(t)
	noHermes(t, srv)
	s := startDoorServer(t)
	if answer != nil {
		fakeReadRoute(t, s.ClientURL(), answer)
	}
	srv.door = testDoor(t, s.ClientURL())
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)
	return srv
}

func getJSON[T any](t *testing.T, srv *server, path, token string) T {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "http://localhost:8080"+path, nil)
	if token != "" {
		req.Header.Set(srv.identity.cfg.Header, token)
	}
	return decode[T](t, serve(srv.routes(), req))
}

// The status chip on the gateway: healthy when the route answers a ping,
// which carries no token; unhealthy, saying so, when the route is silent
// or the bus is down.
func TestTheStatusOnTheGatewayIsTheBusAndAPing(t *testing.T) {
	var pings []lib.ConsoleReadAsk
	srv := gatewayServer(t, func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		if op == lib.ConsoleReadPing {
			pings = append(pings, ask)
		}
		return lib.ConsoleReadAnswer{}
	})
	got := getJSON[statusResponse](t, srv, "/api/status", "Bearer tok")
	if !got.Agent.Healthy || got.Agent.Detail != gatewayHealthyDetail || got.Door != doorGateway {
		t.Fatalf("answered ping: %+v", got)
	}
	if len(pings) != 1 || pings[0].Token != "" {
		t.Fatalf("pings %+v, want one with no token", pings)
	}

	silent := gatewayServer(t, nil)
	start := time.Now()
	got = getJSON[statusResponse](t, silent, "/api/status", "")
	if got.Agent.Healthy || got.Agent.Detail != errConsoleReadSilent.Error() {
		t.Fatalf("silent route: %+v", got)
	}
	if took := time.Since(start); took > consolePingTimeout+2*time.Second {
		t.Fatalf("a silent route held the status for %v, past the ping bound", took)
	}

	// A route that is subscribed but never answers (no "no responders"
	// shortcut): the ping waits out its bound, and no longer.
	mute := gatewayServer(t, nil)
	mnc, err := nats.Connect(mute.door.nc.ConnectedUrl())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(mnc.Close)
	if _, err := mnc.Subscribe(lib.ConsoleReadWildcard, func(*nats.Msg) {}); err != nil {
		t.Fatal(err)
	}
	_ = mnc.Flush()
	start = time.Now()
	got = getJSON[statusResponse](t, mute, "/api/status", "")
	took := time.Since(start)
	if got.Agent.Healthy || got.Agent.Detail != errConsoleReadSilent.Error() || took < consolePingTimeout || took > consolePingTimeout+2*time.Second {
		t.Fatalf("mute route: %+v after %v, want silent after about %v", got.Agent, took, consolePingTimeout)
	}

	down := gatewayServer(t, nil)
	down.door.nc.Close()
	got = getJSON[statusResponse](t, down, "/api/status", "")
	if got.Agent.Healthy || got.Agent.Detail != gatewayBusDownDetail {
		t.Fatalf("bus down: %+v", got)
	}
}

// The scope page on the gateway: the route's scope answer, asked with the
// request's login token, mapped into the page's shape, with retiring
// projects folded into the projects and the watcher not reported.
func TestTheScopeOnTheGatewayIsTheRoutesAnswerInThePagesShape(t *testing.T) {
	two, zero := 2, 0
	boundary := true
	var gotToken string
	srv := gatewayServer(t, func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		if op != lib.ConsoleReadScope {
			return lib.ConsoleReadAnswer{}
		}
		gotToken = ask.Token
		return lib.ConsoleReadAnswer{Scope: &lib.ConsoleScope{
			Present: true, ResolvedAt: "2026-12-17T10:00:00Z", MaxProjects: 50, Resolver: "asset-inventory",
			Projects: []lib.ConsoleScopeProject{
				{ID: "mgmt", Via: []string{"management"}, Outcome: "ok", Clusters: &two},
				{ID: "r2", Via: []string{"folders/1"}, Outcome: "denied", Clusters: &zero},
				{ID: "e2", Via: []string{"explicit"}},
			},
			Clusters: []lib.ScopeCluster{{Project: "mgmt", Location: "us-east1", Cluster: "a"}, {Project: "mgmt", Location: "us-east1", Cluster: "b"}},
			// The publisher's fields (#10228), passed through when present.
			Boundary:   &boundary,
			Containers: []lib.ConsoleScopeContainer{{ID: "folders/1", Outcome: "denied", Projects: 3}},
			Retiring:   []lib.ConsoleScopeRetiring{{ID: "old", Via: []string{"folders/1"}, AbsentSince: "2026-12-16T00:00:00Z"}},
		}}
	})
	got := getJSON[scopeResponse](t, srv, "/api/scope", "Bearer tok")
	if gotToken != "Bearer tok" {
		t.Fatalf("the scope ask carried token %q, want the request's", gotToken)
	}
	if !got.Present || !got.Boundary || got.ResolvedAt != "2026-12-17T10:00:00Z" || got.MaxProjects != 50 || got.Resolver != "asset-inventory" || got.Notice != "" {
		t.Fatalf("header: %+v", got)
	}
	if len(got.Projects) != 4 || got.Projects[3].ID != "old" || got.Projects[3].State != scopeStateRetiring || got.Projects[3].AbsentSince != "2026-12-16T00:00:00Z" {
		t.Fatalf("projects %+v, want three in scope then the retiring one", got.Projects)
	}
	if p := got.Projects[0]; len(p.ClusterRows) != 2 || p.ClusterRows[0].Name != "a" || !p.ClusterRows[0].Ready || p.ClusterRows[0].Profile != "" || p.State != stateInScope {
		t.Fatalf("management project: %+v", p)
	}
	if p := got.Projects[1]; p.Outcome != "denied" || p.Remediation == "" {
		t.Fatalf("denied project: %+v, want its remediation", p)
	}
	if p := got.Projects[2]; p.Outcome != outcomeOK || p.Clusters != nil {
		t.Fatalf("unlisted explicit project: %+v", p)
	}
	if len(got.Clusters) != 2 || got.Summary.TotalProjects != 4 || got.Summary.ErrorProjects != 1 || got.Summary.TotalClusters != 2 {
		t.Fatalf("clusters %d, summary %+v", len(got.Clusters), got.Summary)
	}
	if len(got.Containers) != 1 || got.Containers[0].Remediation == "" {
		t.Fatalf("containers %+v", got.Containers)
	}
	if got.EventWatcher.Status != watcherStatusUnknown || got.EventWatcher.Healthy {
		t.Fatalf("watcher %+v, want unknown: the gateway doesn't report it", got.EventWatcher)
	}
	if got.Schedule.NextAuditAt == "" {
		t.Fatal("the schedule is the console's own and stays")
	}
}

// With no login token (a port-forward) the scope isn't asked for: the page
// gets a notice and the install's own cluster. A refused token gets the
// gateway's reason; a silent gateway reads as unreachable.
func TestTheScopeOnTheGatewayWithoutAScope(t *testing.T) {
	var scopeAsks int
	srv := gatewayServer(t, func(op string, _ lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		if op == lib.ConsoleReadScope {
			scopeAsks++
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadRefused, Message: "your login was refused"}
		}
		return lib.ConsoleReadAnswer{}
	})
	got := getJSON[scopeResponse](t, srv, "/api/scope", "")
	if got.Notice != scopeNeedsLoginNotice || scopeAsks != 0 || got.EventWatcher.Status != watcherStatusUnknown {
		t.Fatalf("no token: notice %q, scope asks %d, watcher %+v", got.Notice, scopeAsks, got.EventWatcher)
	}
	got = getJSON[scopeResponse](t, srv, "/api/scope", "Bearer bad")
	if !strings.Contains(got.Notice, "your login was refused") || scopeAsks != 1 {
		t.Fatalf("refused: notice %q", got.Notice)
	}
	silent := gatewayServer(t, nil)
	got = getJSON[scopeResponse](t, silent, "/api/scope", "Bearer tok")
	if got.EventWatcher.Status != watcherStatusUnreachable || got.EventWatcher.Detail != errConsoleReadSilent.Error() {
		t.Fatalf("silent: watcher %+v", got.EventWatcher)
	}
}

// The environment on the gateway has no Hermes version and never asks
// Hermes for one; with the door off it still does.
func TestTheEnvironmentOnTheGatewayHasNoHermesVersion(t *testing.T) {
	srv := gatewayServer(t, nil)
	rec := serve(srv.routes(), httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/environment", nil))
	var raw struct {
		Versions map[string]any `json:"versions"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &raw); err != nil {
		t.Fatal(err)
	}
	if raw.Versions == nil {
		t.Fatalf("no versions block: %s", rec.Body.String())
	}
	if _, ok := raw.Versions["hermes"]; ok {
		t.Fatalf("versions %v carry hermes on the gateway", raw.Versions)
	}
}

// On the gateway the alerts empty state says the watcher isn't reported,
// in grey: it neither claims monitoring is active nor calls the watcher
// unreachable (#10224 brings the watcher back).
func TestTheAlertsEmptyStateOnTheGatewaySaysTheWatcherIsNotReported(t *testing.T) {
	resp := gatewayScopeResponse(config{}, &lib.ConsoleScope{Present: true}, true, gatewayHealthyDetail, time.Date(2099, 3, 15, 5, 20, 0, 0, time.UTC))
	js, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	script := pageJS(t, "escapeHtml", "CHANNELS", "renderAlertsEmptyStateHtml") +
		"\nconst h = renderAlertsEmptyStateHtml(" + string(js) + ");\n" + `
console.log(JSON.stringify({
  notReported: h.includes("Not reported") && h.includes("badge-grey"),
  noActiveClaim: !h.includes("Proactive fleet monitoring is active."),
  notUnreachable: !h.includes("Unreachable"),
  schedule: h.includes("UTC schedule"),
}));
`
	want := `{"notReported":true,"noActiveClaim":true,"notUnreachable":true,"schedule":true}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("gateway alerts empty state = %s, want %s", got, want)
	}
}

// The environment card leaves the Hermes row out when the console reports
// no Hermes version (on the A2A gateway), and keeps it when it does.
func TestTheEnvironmentCardLeavesHermesOutWithoutAVersion(t *testing.T) {
	script := `const el = { innerHTML: "" };
const $ = () => el;
const releaseHtml = () => "r";
const fmtDate = d => d || "";
let lastEnvironment = null;
` + pageJS(t, "escapeHtml", "renderEnvironment") + `
lastEnvironment = { versions: { kubernetes: "v1.33" } };
renderEnvironment();
const gateway = el.innerHTML;
lastEnvironment = { versions: { kubernetes: "v1.33", hermes: "0.9.1" } };
renderEnvironment();
const door = el.innerHTML;
console.log(JSON.stringify({
  gatewayHasNoHermes: !gateway.includes("Hermes") && !gateway.includes("Agent runtime"),
  doorHasHermes: door.includes("Hermes 0.9.1"),
}));
`
	want := `{"gatewayHasNoHermes":true,"doorHasHermes":true}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("environment card = %s, want %s", got, want)
	}
}
