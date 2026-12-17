package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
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
// projects left out (as the door's page left out every project not in
// scope) and the watcher not reported.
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
	if len(got.Projects) != 3 {
		t.Fatalf("projects %+v, want the three in scope and not the retiring one", got.Projects)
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
	if len(got.Clusters) != 2 || got.Summary.TotalProjects != 3 || got.Summary.OKProjects != 2 || got.Summary.ErrorProjects != 1 || got.Summary.TotalClusters != 2 {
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
	// The gateway answered, so it is up: the watcher reads not reported,
	// never unreachable.
	if got.EventWatcher.Status != watcherStatusUnknown {
		t.Fatalf("refused: watcher %+v, want unknown", got.EventWatcher)
	}
	silent := gatewayServer(t, nil)
	got = getJSON[scopeResponse](t, silent, "/api/scope", "Bearer tok")
	if got.EventWatcher.Status != watcherStatusUnreachable || got.EventWatcher.Detail != errConsoleReadSilent.Error() {
		t.Fatalf("silent: watcher %+v", got.EventWatcher)
	}
}

// The environment on the gateway has no Hermes version and never asks
// Hermes for one (noHermes fails the test on any Hermes request).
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
  notReported: h.includes("No reading") && h.includes("badge-grey"),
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

// The environment card leaves the Hermes row out on the gateway door when
// the console reports no Hermes version, and keeps it otherwise: on the
// agent API door it shows as before, "Hermes ?" when unknown.
func TestTheEnvironmentCardLeavesHermesOutOnTheGateway(t *testing.T) {
	script := `const el = { innerHTML: "" };
const $ = () => el;
const releaseHtml = () => "r";
const fmtDate = d => d || "";
let lastEnvironment = null;
` + pageJS(t, "escapeHtml", "consoleDoor", "gatewayDoor", "renderEnvironment") + `
const card = (door, versions) => { consoleDoor = door; lastEnvironment = { versions }; renderEnvironment(); return el.innerHTML; };
const gateway = card("gateway", { kubernetes: "v1.33" });
const doorUnknown = card("agent-api", { kubernetes: "v1.33" });
const doorKnown = card("agent-api", { kubernetes: "v1.33", hermes: "0.9.1" });
console.log(JSON.stringify({
  gatewayHasNoHermes: !gateway.includes("Hermes") && !gateway.includes("Agent runtime"),
  doorKeepsUnknown: doorUnknown.includes("Hermes ?"),
  doorHasHermes: doorKnown.includes("Hermes 0.9.1"),
}));
`
	want := `{"gatewayHasNoHermes":true,"doorKeepsUnknown":true,"doorHasHermes":true}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("environment card = %s, want %s", got, want)
	}
}

// The scope section puts the gateway's notice (no login, a refusal, a
// trimmed scope) above the roster, and nothing when there is none.
func TestTheScopeSectionShowsTheGatewaysNotice(t *testing.T) {
	script := `const els = { "roster-scope": { innerHTML: "" }, "about-scope": { innerHTML: "" } };
const $ = id => els[id] || null;
const renderScopeRosterHtml = () => "ROSTER";
let lastScope = null;
` + pageJS(t, "escapeHtml", "renderScopeSection") + `
lastScope = { notice: "Sign in <now>" };
renderScopeSection();
const withNotice = els["roster-scope"].innerHTML, about = els["about-scope"].innerHTML;
lastScope = { projects: [] };
renderScopeSection();
const without = els["roster-scope"].innerHTML;
console.log(JSON.stringify({
  noticeFirst: withNotice.startsWith('<div class="roster-card">') && withNotice.includes("Sign in &lt;now&gt;") && withNotice.endsWith("ROSTER"),
  aboutToo: about === withNotice,
  noneWithout: without === "ROSTER",
}));
`
	want := `{"noticeFirst":true,"aboutToo":true,"noneWithout":true}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("scope section = %s, want %s", got, want)
	}
}

// A trimmed scope says so; an answer with no project falls back to the
// install's own cluster, as the door's page did; an answer with neither a
// scope nor a code says the gateway answered without one, and the gateway
// still reads as up.
func TestTheScopeOnTheGatewaySaysWhatIsMissing(t *testing.T) {
	var answer lib.ConsoleReadAnswer
	srv := gatewayServer(t, func(op string, _ lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		if op == lib.ConsoleReadScope {
			return answer
		}
		return lib.ConsoleReadAnswer{}
	})
	srv.cfg.ProjectID, srv.cfg.ClusterName = "home-proj", "home"

	answer = lib.ConsoleReadAnswer{Scope: &lib.ConsoleScope{Present: true, ProjectsTruncated: true,
		Projects: []lib.ConsoleScopeProject{{ID: "p1", Via: []string{"explicit"}}}}}
	if got := getJSON[scopeResponse](t, srv, "/api/scope", "Bearer tok"); got.Notice != scopeTruncatedNotice {
		t.Fatalf("truncated: notice %q", got.Notice)
	}

	answer = lib.ConsoleReadAnswer{Scope: &lib.ConsoleScope{Present: false, Projects: []lib.ConsoleScopeProject{}}}
	got := getJSON[scopeResponse](t, srv, "/api/scope", "Bearer tok")
	if len(got.Projects) != 1 || got.Projects[0].ID != "home-proj" || len(got.Clusters) != 1 || got.Clusters[0].Name != "home" {
		t.Fatalf("no projects: %+v, want the install's own cluster", got.Projects)
	}

	answer = lib.ConsoleReadAnswer{}
	got = getJSON[scopeResponse](t, srv, "/api/scope", "Bearer tok")
	if got.Notice != scopeMissingNotice || got.EventWatcher.Status != watcherStatusUnknown {
		t.Fatalf("no scope: notice %q, watcher %+v", got.Notice, got.EventWatcher)
	}
}

func watcherSrc(off bool, fields map[string]any, unreadable string) watcherSource {
	return watcherSource{off: off, fields: fields, unreadable: unreadable}
}

// warmWatcher puts a reading in the scope's watcher cache, current.
func warmWatcher(srv *server, src watcherSource) {
	srv.watcher.mu.Lock()
	srv.watcher.value, srv.watcher.readAt = &src, time.Now()
	srv.watcher.mu.Unlock()
}

// The watcher block on the gateway, from the PlatformAgent (#10224): the
// spec's switch, then the operator's two gauges, absent with no reading.
func TestTheWatcherOnTheGatewayComesFromThePlatformAgent(t *testing.T) {
	for name, tc := range map[string]struct {
		src     watcherSource
		ok      bool
		status  string
		healthy bool
		detail  string
	}{
		"disabled by spec":     {watcherSrc(true, map[string]any{"clustersRegistered": int64(3), "clustersMonitored": int64(3)}, ""), true, watcherStatusDisabled, false, watcherSpecDisabledDetail},
		"all watched":          {watcherSrc(false, map[string]any{"clustersRegistered": int64(3), "clustersMonitored": int64(3)}, ""), true, watcherStatusWatching, true, "Watching 3 of 3 clusters for Kubernetes Warning events" + watcherAsOfSuffix},
		"some watched":         {watcherSrc(false, map[string]any{"clustersRegistered": int64(3), "clustersMonitored": int64(1)}, ""), true, watcherStatusWatching, true, "Watching 1 of 3 clusters for Kubernetes Warning events" + watcherAsOfSuffix},
		"none watched":         {watcherSrc(false, map[string]any{"clustersRegistered": int64(2), "clustersMonitored": int64(0)}, ""), true, watcherStatusDegraded, false, "Watching 0 of 2 clusters for Kubernetes Warning events" + watcherAsOfSuffix},
		"no clusters yet":      {watcherSrc(false, map[string]any{"clustersRegistered": int64(0), "clustersMonitored": int64(0)}, ""), true, watcherStatusWatching, true, watcherActiveNoClustersDetail + watcherAsOfSuffix},
		"no current reading":   {watcherSrc(false, map[string]any{"sessionsTotal": int64(4)}, ""), true, watcherStatusUnknown, false, watcherNoReadingDetail},
		"no usage block yet":   {watcherSrc(false, nil, ""), true, watcherStatusUnknown, false, watcherNoReadingDetail},
		"PlatformAgent unread": {watcherSrc(false, nil, noServiceAccountReason), false, "", false, ""},
	} {
		got, ok := watcherFromSource(tc.src)
		if ok != tc.ok {
			t.Fatalf("%s: ok %v, want %v", name, ok, tc.ok)
		}
		if ok && (got.Status != tc.status || got.Healthy != tc.healthy || got.Detail != tc.detail || got.Enabled != (tc.status != watcherStatusDisabled)) {
			t.Fatalf("%s: %+v, want status %q healthy %v detail %q", name, got, tc.status, tc.healthy, tc.detail)
		}
	}
}

// Through /api/scope: a current reading replaces the fallback, with or
// without a login; an unreadable PlatformAgent keeps the fallback; and an
// unreachable gateway wins over a warm reading, so the page doesn't say
// "watching" while the status chip says unreachable.
func TestTheScopeOnTheGatewayShowsThePlatformAgentsWatcherReading(t *testing.T) {
	srv := gatewayServer(t, func(string, lib.ConsoleReadAsk) lib.ConsoleReadAnswer { return lib.ConsoleReadAnswer{} })
	warmWatcher(srv, watcherSrc(false, map[string]any{"clustersRegistered": int64(4), "clustersMonitored": int64(3)}, ""))
	for _, token := range []string{"", "Bearer tok"} {
		got := getJSON[scopeResponse](t, srv, "/api/scope", token)
		if got.EventWatcher.Status != watcherStatusWatching || got.EventWatcher.ClustersUp != 3 || got.EventWatcher.ClustersTotal != 4 {
			t.Fatalf("token %q: watcher %+v, want watching 3 of 4", token, got.EventWatcher)
		}
	}
	warmWatcher(srv, watcherSrc(false, nil, noServiceAccountReason))
	if got := getJSON[scopeResponse](t, srv, "/api/scope", ""); got.EventWatcher.Status != watcherStatusUnknown || got.EventWatcher.Detail != watcherNotReportedDetail {
		t.Fatalf("PlatformAgent unread: watcher %+v, want the fallback", got.EventWatcher)
	}

	down := gatewayServer(t, nil) // no route: the gateway doesn't answer
	warmWatcher(down, watcherSrc(false, map[string]any{"clustersRegistered": int64(3), "clustersMonitored": int64(3)}, ""))
	if got := getJSON[scopeResponse](t, down, "/api/scope", "Bearer tok"); got.EventWatcher.Status != watcherStatusUnreachable {
		t.Fatalf("unreachable gateway with a warm reading: watcher %+v, want unreachable", got.EventWatcher)
	}
}

// With no reading yet, the scope doesn't wait for one: it answers with the
// fallback at once and the background read fills the cache for the next load.
func TestTheScopeOnTheGatewayNeverWaitsForAColdReading(t *testing.T) {
	srv := gatewayServer(t, func(string, lib.ConsoleReadAsk) lib.ConsoleReadAnswer { return lib.ConsoleReadAnswer{} })
	start := time.Now()
	got := getJSON[scopeResponse](t, srv, "/api/scope", "")
	if took := time.Since(start); took > time.Second {
		t.Fatalf("a cold reading held the scope for %v", took)
	}
	if got.EventWatcher.Status != watcherStatusUnknown || got.EventWatcher.Detail != watcherReadingDetail {
		t.Fatalf("cold: watcher %+v, want unknown while the first read runs", got.EventWatcher)
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		srv.watcher.mu.Lock()
		cached, refreshing := srv.watcher.value != nil, srv.watcher.refreshing
		srv.watcher.mu.Unlock()
		if cached && !refreshing {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("the background read didn't fill the cache")
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// One refresh at a time: loads past the TTL while a refresh runs start no
// second one, and are served the stale reading meanwhile.
func TestTheWatcherReadingRefreshesOnceAndServesStale(t *testing.T) {
	var starts atomic.Int32
	onWatcherRefresh = func() { starts.Add(1) }
	t.Cleanup(func() { onWatcherRefresh = nil })
	_, srv := setupServer(t)
	stale := watcherSrc(false, map[string]any{"clustersRegistered": int64(1), "clustersMonitored": int64(1)}, "")
	srv.watcher.mu.Lock()
	srv.watcher.value, srv.watcher.readAt, srv.watcher.refreshing = &stale, time.Now().Add(-2*watcherCacheTTL), true
	srv.watcher.mu.Unlock()
	for i := 0; i < 5; i++ {
		if got := srv.cachedWatcherSource(); got == nil || got.fields["clustersMonitored"] != int64(1) {
			t.Fatalf("load %d: %+v, want the stale reading served", i, got)
		}
	}
	srv.watcher.mu.Lock()
	still := srv.watcher.refreshing && srv.watcher.value == &stale
	srv.watcher.mu.Unlock()
	if !still || starts.Load() != 0 {
		t.Fatalf("loads started %d refreshes while one was running, want none", starts.Load())
	}
	// Once it settles, one load past the TTL starts exactly one.
	srv.watcher.mu.Lock()
	srv.watcher.refreshing = false
	srv.watcher.mu.Unlock()
	srv.cachedWatcherSource()
	srv.cachedWatcherSource()
	if starts.Load() != 1 {
		t.Fatalf("%d refreshes after the first settled, want 1", starts.Load())
	}
}

// The install-cluster card (no projects in the scope) reads ok on the
// gateway only when the watcher watches every cluster; on the agent API door
// it reads off the watcher's health as before.
func TestTheInstallClusterCardOnTheGatewayNeedsEveryClusterWatched(t *testing.T) {
	script := pageJS(t, "escapeHtml", "lastInsights", "lastScope", "scopeOutcomeBadgeHtml", "consoleDoor", "gatewayDoor", "renderScopeRosterHtml") + `
lastInsights = {cluster: {name: "prod-a", project: "proj-a", location: "us-central1"}};
const card = (door, up, total) => { consoleDoor = door; return renderScopeRosterHtml({projects: [], containers: [], event_watcher: {enabled: true, healthy: true, status: "watching", clusters_up: up, clusters_total: total}}); };
console.log(JSON.stringify({
  gatewayPartial: card("gateway", 1, 3).includes(scopeOutcomeBadgeHtml("unknown")),
  gatewayAll: card("gateway", 3, 3).includes(scopeOutcomeBadgeHtml("ok")),
  doorPartial: card("agent-api", 1, 3).includes(scopeOutcomeBadgeHtml("ok")),
}));
`
	want := `{"gatewayPartial":true,"gatewayAll":true,"doorPartial":true}`
	if got := runPageJS(t, script); got != want {
		t.Fatalf("install-cluster card = %s, want %s", got, want)
	}
}

// One GET of the PlatformAgent, end to end: the spec switch and the gauges
// come through the usage allowlist; a refused GET is unreadable.
func TestTheWatcherReadingIsOneGetOfThePlatformAgent(t *testing.T) {
	var paths []string
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		if strings.HasSuffix(r.URL.Path, "/platformagents/denied") {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		_, _ = w.Write([]byte(`{"spec":{"harness":{"eventWatcher":{"enabled":false}}},"status":{"usage":{"clustersRegistered":5,"clustersMonitored":4}}}`))
	}))
	t.Cleanup(api.Close)
	_, srv := setupServer(t)
	srv.kube = &kubeClient{base: api.URL, client: api.Client()}
	srv.cfg.PodNamespace, srv.cfg.PlatformAgentName = "kube-agents", "platform"
	src := srv.readWatcherSource(context.Background())
	if src.unreadable != "" || !src.off || src.fields["clustersRegistered"] != int64(5) || src.fields["clustersMonitored"] != int64(4) {
		t.Fatalf("reading %+v", src)
	}
	if len(paths) != 1 || paths[0] != "/apis/kubeagents.x-k8s.io/v1alpha1/namespaces/kube-agents/platformagents/platform" {
		t.Fatalf("requests %v, want the one PlatformAgent GET", paths)
	}
	srv.cfg.PlatformAgentName = "denied"
	if src := srv.readWatcherSource(context.Background()); src.unreadable == "" {
		t.Fatalf("a refused GET read as %+v, want unreadable", src)
	}
}

// A cold read that times out is kept, so the page can say why, but tried
// again after watcherRetryAfter rather than a whole TTL.
func TestAColdWatcherReadThatTimesOutRetriesSoon(t *testing.T) {
	old := watcherReadTimeout
	watcherReadTimeout = 50 * time.Millisecond
	t.Cleanup(func() { watcherReadTimeout = old })
	release := make(chan struct{})
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(func() { close(release); api.Close() })
	_, srv := setupServer(t)
	srv.kube = &kubeClient{base: api.URL, client: api.Client()}
	srv.cfg.PodNamespace, srv.cfg.PlatformAgentName = "kube-agents", "platform"
	srv.cachedWatcherSource()
	deadline := time.Now().Add(5 * time.Second)
	for {
		srv.watcher.mu.Lock()
		v, readAt, refreshing := srv.watcher.value, srv.watcher.readAt, srv.watcher.refreshing
		srv.watcher.mu.Unlock()
		if v != nil && !refreshing {
			if v.unreadable == "" {
				t.Fatalf("a timed-out read stored as %+v, want unreadable", v)
			}
			if age := time.Since(readAt); age < watcherCacheTTL-watcherRetryAfter-time.Second {
				t.Fatalf("a timed-out cold read is stamped %v old, want a retry within about %v", age, watcherRetryAfter)
			}
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("the timed-out read never settled")
		}
		time.Sleep(10 * time.Millisecond)
	}
}
