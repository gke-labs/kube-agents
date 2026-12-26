package main

import (
	"bytes"
	"encoding/json"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"strings"
	"testing"
)

const (
	listedHostName = "console.agents.internal.example"
	podPeer        = "10.8.1.7:41000"
	// gatewayReadyPath is the readiness path the chart sets with the block.
	gatewayReadyPath = "/healthz/gateway"
)

// gatewaySetup is setup with one ingress gateway host listed.
func gatewaySetup(t *testing.T) http.Handler {
	t.Helper()
	_, s := setupServer(t)
	s.cfg.GatewayHosts = map[string]bool{listedHostName: true}
	return s.routes()
}

// gatewayGet is a GET of /api/status as the ingress gateway would forward it.
func gatewayGet(host, peer string) *http.Request {
	req := httptest.NewRequest(http.MethodGet, "http://"+host+"/api/status", nil)
	req.RemoteAddr = peer
	req.Header.Set(headerForwardedProto, "https")
	return req
}

func captureLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	prev := log.Writer()
	log.SetOutput(&buf)
	t.Cleanup(func() { log.SetOutput(prev) })
	return &buf
}

func TestListedHostIsServedFromThePodNetworkOnly(t *testing.T) {
	h := gatewaySetup(t)
	for _, tc := range []struct {
		name, host, peer string
		want             int
	}{
		{"listed host from a pod", listedHostName, podPeer, http.StatusOK},
		{"listed host, case ignored", "Console.Agents.Internal.Example", podPeer, http.StatusOK},
		{"listed host from an Istio sidecar", listedHostName, "127.0.0.6:41000", http.StatusOK},
		{"listed host from a link-local peer", listedHostName, "169.254.4.6:41000", http.StatusOK},
		{"listed host from loopback v4", listedHostName, "127.0.0.1:41000", http.StatusForbidden},
		{"listed host from loopback v6", listedHostName, "[::1]:41000", http.StatusForbidden},
		{"listed host from mapped loopback", listedHostName, "[::ffff:127.0.0.1]:41000", http.StatusForbidden},
		{"listed host with port 443", listedHostName + ":443", podPeer, http.StatusForbidden},
		{"listed host with port 8080", listedHostName + ":8080", podPeer, http.StatusForbidden},
		{"suffix of the listed host", "agents.internal.example", podPeer, http.StatusForbidden},
		{"prefix of the listed host", "console.agents.internal", podPeer, http.StatusForbidden},
		{"listed host under another name", "x." + listedHostName, podPeer, http.StatusForbidden},
		{"another host", "rebind.attacker.example", podPeer, http.StatusForbidden},
		{"loopback name from v4 loopback", "localhost:8080", "127.0.0.1:41000", http.StatusOK},
		{"loopback name from v6 loopback", "[::1]:8080", "[::1]:41000", http.StatusOK},
		{"loopback name from mapped loopback", "127.0.0.1:8080", "[::ffff:127.0.0.1]:41000", http.StatusOK},
		{"loopback name from a pod", "localhost:8080", podPeer, http.StatusForbidden},
		{"loopback name from an Istio sidecar", "localhost:8080", "127.0.0.6:41000", http.StatusForbidden},
	} {
		if rec := serve(h, gatewayGet(tc.host, tc.peer)); rec.Code != tc.want {
			t.Errorf("%s: status %d, want %d", tc.name, rec.Code, tc.want)
		}
	}
}

func TestWithNoHostListedThePeerAddressIsNotConsulted(t *testing.T) {
	_, h := setup(t)
	req := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)
	req.RemoteAddr = podPeer
	if rec := serve(h, req); rec.Code != http.StatusOK {
		t.Errorf("loopback name from a pod with no host listed: status %d, want 200", rec.Code)
	}
	if rec := serve(h, gatewayGet(listedHostName, podPeer)); rec.Code != http.StatusForbidden {
		t.Errorf("unlisted host: status %d, want 403", rec.Code)
	}
}

func TestListedHostRefusesPlainHTTP(t *testing.T) {
	h := gatewaySetup(t)
	for _, tc := range []struct {
		name   string
		protos []string
		want   int
	}{
		{"no header", nil, http.StatusForbidden},
		{"http", []string{"http"}, http.StatusForbidden},
		{"https then http: the nearest proxy wrote http", []string{"https", "http"}, http.StatusForbidden},
		{"one value, https,http", []string{"https,http"}, http.StatusForbidden},
		{"http then https: the nearest proxy wrote https", []string{"http", "https"}, http.StatusOK},
		{"one value, http, https", []string{"http, https"}, http.StatusOK},
		{"HTTPS", []string{"HTTPS"}, http.StatusOK},
	} {
		req := gatewayGet(listedHostName, podPeer)
		req.Header.Del(headerForwardedProto)
		for _, p := range tc.protos {
			req.Header.Add(headerForwardedProto, p)
		}
		rec := serve(h, req)
		if rec.Code != tc.want {
			t.Errorf("%s: status %d, want %d", tc.name, rec.Code, tc.want)
		}
		if tc.want == http.StatusForbidden && !strings.Contains(rec.Body.String(), headerForwardedProto) {
			t.Errorf("%s: the refusal does not name %s: %s", tc.name, headerForwardedProto, rec.Body.String())
		}
	}
	// A port-forward carries no such header and is not asked for one.
	local := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)
	local.RemoteAddr = "127.0.0.1:41000"
	if rec := serve(h, local); rec.Code != http.StatusOK {
		t.Errorf("port-forward without %s: status %d, want 200", headerForwardedProto, rec.Code)
	}
}

func TestListedHostAnswersCarryHSTS(t *testing.T) {
	h := gatewaySetup(t)
	served := serve(h, gatewayGet(listedHostName, podPeer))
	if got := served.Header().Get(headerHSTS); got != "max-age=86400" {
		t.Errorf("served answer: %s = %q, want one day without includeSubDomains", headerHSTS, got)
	}
	plain := gatewayGet(listedHostName, podPeer)
	plain.Header.Set(headerForwardedProto, "http")
	if got := serve(h, plain).Header().Get(headerHSTS); got == "" {
		t.Errorf("refused plain-http answer on a listed host carries no %s", headerHSTS)
	}
	if got := serve(h, gatewayGet(listedHostName, "127.0.0.1:41000")).Header().Get(headerHSTS); got == "" {
		t.Errorf("refused answer to a listed host on loopback carries no %s", headerHSTS)
	}
	local := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)
	local.RemoteAddr = "127.0.0.1:41000"
	if got := serve(h, local).Header().Get(headerHSTS); got != "" {
		t.Errorf("port-forward answer carries %s = %q", headerHSTS, got)
	}
}

func TestListedHostPostNeedsItsOwnHTTPSOrigin(t *testing.T) {
	h := gatewaySetup(t)
	post := func(origin string) *http.Request {
		req := chatReq(`{"message":"hi"}`)
		req.Host = listedHostName
		req.RemoteAddr = podPeer
		req.Header.Set(headerForwardedProto, "https")
		if origin != "" {
			req.Header.Set("Origin", origin)
		}
		return req
	}
	for _, tc := range []struct {
		name, origin string
		want         int
	}{
		{"own https origin", "https://" + listedHostName, http.StatusOK},
		{"no origin", "", http.StatusForbidden},
		{"http origin", "http://" + listedHostName, http.StatusForbidden},
		{"https origin for another host", "https://evil.example", http.StatusForbidden},
		{"own origin with a port", "https://" + listedHostName + ":8443", http.StatusForbidden},
		{"null origin", "null", http.StatusForbidden},
	} {
		if rec := serve(h, post(tc.origin)); rec.Code != tc.want {
			t.Errorf("%s: status %d, want %d: %s", tc.name, rec.Code, tc.want, rec.Body.String())
		}
	}
	// Loopback requests are checked as with no host listed: no Origin passes.
	local := chatReq(`{"message":"hi"}`)
	local.RemoteAddr = "127.0.0.1:41000"
	if rec := serve(h, local); rec.Code != http.StatusOK {
		t.Errorf("port-forward POST without Origin: status %d, want 200", rec.Code)
	}
}

func TestEveryRouteHasItsGuardsWithAHostListed(t *testing.T) {
	h := gatewaySetup(t)
	for _, r := range registeredRoutes(t) {
		method, path := r[0], routePath(r[1])
		if path == "/healthz" || path == gatewayReadyPath {
			continue
		}
		for name, mutate := range map[string]func(*http.Request){
			"a foreign Host":                  func(q *http.Request) { q.Host = "rebind.attacker.example" },
			"the listed host on loopback":     func(q *http.Request) { q.RemoteAddr = "127.0.0.1:41000" },
			"a loopback name from a pod":      func(q *http.Request) { q.Host = "localhost:8080" },
			"plain http":                      func(q *http.Request) { q.Header.Set(headerForwardedProto, "http") },
			"the listed host carrying a port": func(q *http.Request) { q.Host = listedHostName + ":443" },
		} {
			req := httptest.NewRequest(method, "http://"+listedHostName+path, strings.NewReader(`{}`))
			req.RemoteAddr = podPeer
			req.Header.Set(headerForwardedProto, "https")
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(consoleHeader, consoleHeaderValue)
			req.Header.Set("Origin", "https://"+listedHostName)
			mutate(req)
			if rec := serve(h, req); rec.Code != http.StatusForbidden {
				t.Errorf("%s %s with %s: status %d, want 403", method, path, name, rec.Code)
			}
		}
		if method != http.MethodPost {
			continue
		}
		noOrigin := httptest.NewRequest(method, "http://"+listedHostName+path, strings.NewReader(`{}`))
		noOrigin.RemoteAddr = podPeer
		noOrigin.Header.Set(headerForwardedProto, "https")
		noOrigin.Header.Set("Content-Type", "application/json")
		noOrigin.Header.Set(consoleHeader, consoleHeaderValue)
		if rec := serve(h, noOrigin); rec.Code != http.StatusForbidden {
			t.Errorf("%s %s on a listed host without Origin: status %d, want 403", method, path, rec.Code)
		}
	}
}

func TestHealthzAnswersAnyHostWithAHostListed(t *testing.T) {
	h := gatewaySetup(t)
	req := httptest.NewRequest(http.MethodGet, "http://10.0.0.5:8080/healthz", nil)
	if rec := serve(h, req); rec.Code != http.StatusOK {
		t.Errorf("kubelet probe by pod IP: status %d, want 200", rec.Code)
	}
}

func TestGatewayReadinessPathAnswersTheKubelet(t *testing.T) {
	for name, h := range map[string]http.Handler{"with a host listed": gatewaySetup(t), "with none": func() http.Handler { _, h := setup(t); return h }()} {
		req := httptest.NewRequest(http.MethodGet, "http://10.0.0.5:8080"+gatewayReadyPath, nil)
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Errorf("%s: kubelet readiness probe by pod IP: status %d, want 200", name, rec.Code)
		}
	}
}

func TestHostRefusalNamesTheHostsTheConsoleAnswers(t *testing.T) {
	h := gatewaySetup(t)
	rec := serve(h, gatewayGet("rebind.attacker.example", podPeer))
	if !strings.Contains(rec.Body.String(), listedHostName) {
		t.Errorf("the 403 does not name the listed host: %s", rec.Body.String())
	}
}

func TestGatewayRequestsAreLoggedAndPortForwardsAreNot(t *testing.T) {
	h := gatewaySetup(t)
	buf := captureLog(t)

	req := gatewayGet(listedHostName, podPeer)
	req.URL.RawQuery = "token=not-for-the-log"
	serve(h, req)
	line := buf.String()
	for _, want := range []string{"gateway request", "method=GET", `path="/api/status"`, `host="` + listedHostName + `"`, "status=200", "peer=10.8.1.7"} {
		if !strings.Contains(line, want) {
			t.Errorf("request log line lacks %q: %s", want, line)
		}
	}
	if strings.Contains(line, "not-for-the-log") {
		t.Errorf("the query string reached the log: %s", line)
	}

	buf.Reset()
	local := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)
	local.RemoteAddr = "127.0.0.1:41000"
	serve(h, local)
	if buf.Len() != 0 {
		t.Errorf("a port-forward request was logged: %s", buf.String())
	}

	buf.Reset()
	long := strings.Repeat("a", 4*refusedValueLogMax) + ".example"
	serve(h, gatewayGet(long, podPeer))
	refusal := buf.String()
	if !strings.Contains(refusal, "gateway refusal reason=host_not_allowed") {
		t.Errorf("the refusal was not logged: %s", refusal)
	}
	if strings.Contains(refusal, strings.Repeat("a", refusedValueLogMax+1)) {
		t.Errorf("the refused value is not bounded in the log: %d bytes", len(refusal))
	}
}

func TestWithNoHostListedNothingIsLogged(t *testing.T) {
	_, h := setup(t)
	buf := captureLog(t)
	serve(h, gatewayGet("rebind.attacker.example", podPeer))
	serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil))
	if buf.Len() != 0 {
		t.Errorf("a console with no host listed logged a request: %s", buf.String())
	}
}

func TestParseGatewayHosts(t *testing.T) {
	if hosts, err := parseGatewayHosts(""); err != nil || len(hosts) != 0 {
		t.Errorf("unset: %v, %v; want no hosts and no error", hosts, err)
	}
	hosts, err := parseGatewayHosts("console.agents.internal.example, second.example")
	if err != nil || !hosts["console.agents.internal.example"] || !hosts["second.example"] || len(hosts) != 2 {
		t.Errorf("two hosts: %v, %v", hosts, err)
	}
	for _, bad := range []string{
		"console.example:443", "localhost", "127.0.0.1", "::1", "10.0.0.5", "*.example", "Console.example",
		"https://console.example", "console.example/path", "console.example.", "-console.example",
		"a.example,b.example,c.example,d.example,e.example",
	} {
		if got, err := parseGatewayHosts(bad); err == nil {
			t.Errorf("%q: accepted as %v, want a refusal", bad, got)
		}
	}
}

// The page loaded through an ingress gateway has no port-forward to check: its
// not-reachable text names the port-forward on a loopback name only.
func TestPageNotReachableTextDependsOnWhereItWasLoaded(t *testing.T) {
	raw, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	page := string(raw)
	if n := strings.Count(page, "Is the port-forward still running?"); n != 1 {
		t.Errorf("the port-forward question appears %d times; want once, inside unreachableText", n)
	}
	for _, want := range []string{
		`const LOOPBACK_HOSTNAMES = ["localhost", "127.0.0.1", "[::1]"];`,
		"if (LOOPBACK_HOSTNAMES.includes(window.location.hostname)) {",
		"the ingress gateway and the console's host list",
		"error: unreachableText() + err.message,",
	} {
		if !strings.Contains(strings.Join(strings.Fields(page), " "), strings.Join(strings.Fields(want), " ")) {
			t.Errorf("index.html is missing %q", want)
		}
	}
}

// A page loaded through an ingress gateway reloads when the ingress gateway's
// login answers in the console's place; on a loopback name the page's fetch
// is left as it is.
func TestPageReloadsForTheLoginOffLoopbackOnly(t *testing.T) {
	raw, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	page := strings.Join(strings.Fields(string(raw)), " ")
	for _, want := range []string{
		"if (!LOOPBACK_HOSTNAMES.includes(window.location.hostname)) { const plainFetch = window.fetch.bind(window);",
		`if (!path.startsWith(CONSOLE_API_PREFIX)) return plainFetch(input, init);`,
		`const resp = await plainFetch(input, { ...init, redirect: "manual" });`,
		"if (await answeredByTheLogin(resp)) reloadForLogin();",
		`if (resp.type === "opaqueredirect" || resp.status === HTTP_UNAUTHORIZED) return true;`,
		"if (Date.now() - last < LOGIN_RELOAD_MIN_INTERVAL_MS) return;",
		`const IDENTITY_TOKEN_REFUSED = "identity_token_refused";`,
		`if (type.startsWith("text/html")) return resp.status < HTTP_SERVER_ERROR;`,
	} {
		if !strings.Contains(page, want) {
			t.Errorf("index.html is missing %q", want)
		}
	}
	if n := strings.Count(page, "window.location.reload()"); n != 1 {
		t.Errorf("the page reloads in %d places; want one, inside reloadForLogin", n)
	}
	// Every request the page makes to its own server goes to a path the
	// wrapper covers.
	for _, call := range regexp.MustCompile("fetch\\(\\s*[\"`]([^\"`]*)").FindAllStringSubmatch(string(raw), -1) {
		if !strings.HasPrefix(call[1], "/api/") {
			t.Errorf("the page fetches %q, outside %s", call[1], "/api/")
		}
	}
}

// The sign-out addresses each layer accepts and refuses; the chart's test
// (tests/test_chart_web_console.py) holds the same lists.
var (
	signOutURLsAccepted = []string{
		"/",
		"/oauth2/sign_out",
		"/oauth2/sign_out?rd=https%3A%2F%2Flogin.example.com%2Flogout",
		"https://login.example.com",
		"https://login.example.com/logout",
		"https://login.example.com:8443/logout?client_id=console#done",
		// The percent-encoded dollar sign holds no "$", so nothing expands it.
		"/oauth2/sign_out?rd=%24(PORT)",
		"https://login.example.com/logout?next=%24%24#%24",
		// The host is DNS labels in either case: one label, an IPv4 address
		// and a label of 63 characters pass.
		"https://LOGIN.Example.COM/logout",
		"https://login/logout",
		"https://192.0.2.10/logout",
		"https://a-b.example.com/logout",
		"https://" + strings.Repeat("a", 63) + ".example.com/logout",
		// The port is 1 to 65535.
		"https://login.example.com:1/logout",
		"https://login.example.com:443/logout",
		"https://login.example.com:65535/logout",
		"/" + strings.Repeat("a", gatewaySignOutURLMax-1),
	}
	signOutURLsRefused = []string{
		"javascript:alert(1)",
		"data:text/html,x",
		"http://login.example.com/logout",
		"//login.example.com/logout",
		`/\login.example.com`,
		`/a\b`,
		`https://login.example.com\@other.example`,
		"https://user:pw@login.example.com/",
		"https:///logout",
		"HTTPS://login.example.com/logout",
		"sign_out",
		"/sign out",
		"/sign\tout",
		"/sign\nout",
		" /sign_out",
		"/sign_out\x7f",
		"/sign_out\x00",
		"/café",
		// Kubernetes expands $(NAME) and turns $$ into $ in a container's env
		// value, so no "$" is accepted anywhere.
		"$",
		"/$",
		"/sign_out$",
		"/$(PORT)",
		"/oauth2/sign_out?rd=$(HERMES_URL)",
		"/oauth2/sign_out#$(PORT)",
		"/a$$b",
		"/$$(PORT)",
		"https://login.example.com$",
		"https://$(PORT)/logout",
		"https://login.example.com:$(PORT)/logout",
		"https://login.example.com/$(PORT)",
		"https://login.example.com/logout?rd=$(HERMES_URL)",
		"https://login.example.com/logout#$(PORT)",
		"https://login.example.com/logout?next=$$",
		// A host that is not DNS labels.
		"https://./x",
		"https://-/x",
		"https://a..b/x",
		"https://.example.com/x",
		"https://-a.example.com/x",
		"https://a-.example.com/x",
		"https://login.example.com./x",
		"https://login_1.example.com/x",
		"https://[::1]/x",
		"https://" + strings.Repeat("a", 64) + ".example.com/x",
		// A port outside 1 to 65535, with a leading zero, or empty.
		"https://login.example.com:0/x",
		"https://login.example.com:65536/x",
		"https://login.example.com:70000/x",
		"https://login.example.com:99999/x",
		"https://login.example.com:100000/x",
		"https://login.example.com:0443/x",
		"https://login.example.com:00443/x",
		"https://login.example.com:/x",
		"/" + strings.Repeat("a", gatewaySignOutURLMax),
	}
)

// signOutCharacterTaken is the set the pattern's two character classes take:
// printable ASCII without the dollar sign and the backslash, and without the
// slash as the first character after the path's own.
func signOutCharacterTaken(c rune, first bool) bool {
	return c > ' ' && c < 0x7f && c != '$' && c != '\\' && (c != '/' || !first)
}

// signOutCharacterProbes puts every ASCII code point, and some beyond, as the
// first character after the slash and as a later one, in both forms.
func signOutCharacterProbes() (values []string, want []bool) {
	points := []rune{0xa0, 0xe9, 0x2028, 0xfffd, 0x1f600}
	for c := rune(0); c < 0x80; c++ {
		points = append(points, c)
	}
	for _, c := range points {
		for prefix, first := range map[string]bool{
			"/":                          true,
			"/a":                         false,
			"/a/":                        false,
			"https://login.example.com/": false,
			"https://login.example.com?": false,
			"https://login.example.com#": false,
		} {
			values = append(values, prefix+string(c), prefix+string(c)+"z")
			want = append(want, signOutCharacterTaken(c, first), signOutCharacterTaken(c, first))
		}
	}
	return values, want
}

func TestParseGatewaySignOutURL(t *testing.T) {
	if got, err := parseGatewaySignOutURL(""); got != "" || err != nil {
		t.Errorf("unset: got %q, %v; want none and no error", got, err)
	}
	for _, good := range signOutURLsAccepted {
		if got, err := parseGatewaySignOutURL(good); got != good || err != nil {
			t.Errorf("%q: got %q, %v; want it unchanged", good, got, err)
		}
	}
	for _, bad := range signOutURLsRefused {
		got, err := parseGatewaySignOutURL(bad)
		if err == nil || got != "" {
			t.Errorf("%q: accepted as %q, want a refusal", bad, got)
			continue
		}
		if msg := err.Error(); !strings.HasPrefix(msg, envGatewaySignOutURL+`="`) || strings.ContainsAny(msg, "\n\t\x00") || len(msg) > 2*refusedValueLogMax+len(envGatewaySignOutURL)+120 {
			t.Errorf("%q: the refusal is not one bounded, quoted line: %q", bad, msg)
		}
	}
}

// A "$" is refused at every place in an address that is accepted without it,
// and the refusal names the character.
func TestParseGatewaySignOutURLRefusesADollarSignAnywhere(t *testing.T) {
	for _, good := range signOutURLsAccepted {
		if len(good) == gatewaySignOutURLMax {
			continue // one more character is refused for its length
		}
		for i := 0; i <= len(good); i++ {
			bad := good[:i] + "$" + good[i:]
			if got, err := parseGatewaySignOutURL(bad); err == nil {
				t.Errorf("%q: accepted as %q, want a refusal", bad, got)
				break
			}
		}
	}
	_, err := parseGatewaySignOutURL("/oauth2/sign_out?rd=$(PORT)")
	if err == nil || !strings.HasSuffix(err.Error(), " and with no $") {
		t.Errorf("the refusal does not name the dollar sign: %v", err)
	}
}

// The classes name each punctuation character; this holds the set they take,
// one code point at a time, for the server and for the page.
func TestSignOutURLTakesPrintableASCIIWithoutDollarAndBackslash(t *testing.T) {
	values, want := signOutCharacterProbes()
	for i, value := range values {
		if _, err := parseGatewaySignOutURL(value); (err == nil) != want[i] {
			t.Errorf("server: %q accepted=%v, want %v", value, err == nil, want[i])
		}
	}
	probes, _ := json.Marshal(values)
	script := pageJS(t, "LOOPBACK_HOSTNAMES", "SIGN_OUT_URL_MAX", "SIGN_OUT_URL_PATTERN", "signOutHref") + `
console.log(JSON.stringify(` + string(probes) + `.map((v) => signOutHref(v, "console.agents.internal.example") === v)));`
	var got []bool
	if err := json.Unmarshal([]byte(runPageJS(t, script)), &got); err != nil || len(got) != len(want) {
		t.Fatalf("page: %d answers, %v; want %d", len(got), err, len(want))
	}
	for i, value := range values {
		if got[i] != want[i] {
			t.Errorf("page: %q accepted=%v, want %v", value, got[i], want[i])
		}
	}
}

// main() refuses to start on a sign-out address the page may not link to, as
// it does on a bad host list. No test runs main(), so this reads main.go.
func TestMainRefusesToStartOnABadSignOutURL(t *testing.T) {
	raw, err := os.ReadFile(mainSourceFile)
	if err != nil {
		t.Fatal(err)
	}
	source := strings.Join(strings.Fields(string(raw)), " ")
	want := `signOutURL, err := parseGatewaySignOutURL(os.Getenv(envGatewaySignOutURL)) if err != nil { log.Fatalf(logPrefix+"refusing to start: %v", err) } cfg.SignOutURL = signOutURL`
	if strings.Count(source, want) != 1 {
		t.Errorf("%s does not hold, once: %s", mainSourceFile, want)
	}
	if strings.Count(source, "parseGatewaySignOutURL(") != 1 {
		t.Errorf("%s reads the sign-out address in more than one place", mainSourceFile)
	}
}

// The sign-out address travels from the configuration to /api/status; unset,
// the answer carries no such field.
func TestStatusCarriesTheSignOutURL(t *testing.T) {
	for _, want := range []string{"/oauth2/sign_out", "https://login.example.com/logout", ""} {
		_, s := setupServer(t)
		s.cfg.SignOutURL = want
		rec := serve(s.routes(), httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil))
		var body map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		got, present := body["sign_out_url"]
		if want == "" {
			if present {
				t.Errorf("unset: status carries sign_out_url %v, want no field", got)
			}
			continue
		}
		if got != want {
			t.Errorf("status sign_out_url = %v, want %q", got, want)
		}
	}
}

// The page checks the address again, shows the link last in the header off a
// loopback name only, and builds it without innerHTML.
func TestPageShowsSignOutOffLoopbackForAnAcceptedAddressOnly(t *testing.T) {
	accepted, _ := json.Marshal(signOutURLsAccepted)
	refused, _ := json.Marshal(signOutURLsRefused)
	script := `const made = [];
const header = { children: [], appendChild(el) { this.children.push(el); } };
const document = {
  createElement(tag) {
    const el = { tag, style: {}, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; },
      remove() { header.children = header.children.filter((c) => c !== this); },
      set innerHTML(_) { throw new Error("innerHTML is set"); } };
    made.push(el);
    return el;
  },
  querySelector(sel) { if (sel !== ".header-actions") throw new Error(sel); return header; },
};
const $ = (id) => header.children.find((c) => c.id === id) || null;
const window = { location: { hostname: "console.agents.internal.example" } };
` + pageJS(t, "LOOPBACK_HOSTNAMES", "SIGN_OUT_URL_MAX", "SIGN_OUT_URL_PATTERN", "signOutHref", "showSignOut") + `
const out = [];
const host = window.location.hostname;
for (const good of ` + string(accepted) + `) if (signOutHref(good, host) !== good) out.push("refused " + JSON.stringify(good));
for (const bad of ` + string(refused) + `.concat([undefined, null, 7, "", {}])) if (signOutHref(bad, host) !== "") out.push("accepted " + JSON.stringify(bad));
for (const loopback of LOOPBACK_HOSTNAMES) if (signOutHref("/oauth2/sign_out", loopback) !== "") out.push("shown on " + loopback);
header.children.push({ id: "btn-about" });
showSignOut("javascript:alert(1)");
showSignOut(undefined);
if (made.length !== 0) out.push("a link was built for a refused address");
showSignOut("/oauth2/sign_out");
showSignOut("/oauth2/sign_out");
const link = header.children[header.children.length - 1];
if (made.length !== 1 || header.children.length !== 2) out.push("want one link, last in the header; built " + made.length);
if (link.tag !== "a" || link.attrs.href !== "/oauth2/sign_out" || link.textContent !== "Sign out" || link.rel !== "noopener noreferrer" || "target" in link)
  out.push("link is " + JSON.stringify(link));
showSignOut("https://login.example.com/logout");
if (link.attrs.href !== "https://login.example.com/logout" || made.length !== 1) out.push("the address did not follow the status");
showSignOut("");
if (header.children.length !== 1) out.push("the link stayed after the address was removed");
window.location.hostname = "localhost";
showSignOut("/oauth2/sign_out");
if (header.children.length !== 1) out.push("a link is shown on a port-forward");
console.log(out.join("\n") || "ok");`
	if got := runPageJS(t, script); got != "ok" {
		t.Errorf("page sign-out link:\n%s", got)
	}
	page := strings.Join(strings.Fields(pageSource(t)), " ")
	if want := "showSignOut(data.sign_out_url);"; strings.Count(page, want) != 1 {
		t.Errorf("index.html does not call %q once, from the status poll", want)
	}
}
