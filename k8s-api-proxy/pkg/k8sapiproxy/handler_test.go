package k8sapiproxy

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

type staticAuthenticator struct {
	caller *CallerIdentity
	err    error
}

func (a staticAuthenticator) AuthenticateRequest(*http.Request) (*CallerIdentity, error) {
	return a.caller, a.err
}

var shellCaller = staticAuthenticator{caller: &CallerIdentity{Username: "system:serviceaccount:agents:shell"}}

type recordingTransport struct {
	calls     int
	clusterID string
	req       *http.Request
	body      string
	err       error
	// response, when set, builds the upstream response instead of an empty PodList.
	response func(req *http.Request) *http.Response
}

func (rt *recordingTransport) RoundTripCluster(_ context.Context, clusterID string, req *http.Request) (*http.Response, error) {
	rt.calls++
	rt.clusterID = clusterID
	rt.req = req.Clone(context.Background())
	if req.Body != nil {
		b, _ := io.ReadAll(req.Body)
		rt.body = string(b)
	}
	if rt.err != nil {
		return nil, rt.err
	}
	if rt.response != nil {
		return rt.response(req), nil
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": []string{contentTypeJSON}},
		Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","items":[]}`)),
		Request:    req,
	}, nil
}

// The Basic credentials are fake. Tests build their Basic headers at run time with
// basicAuthHeader, so no literal in this package reads as a credential to a secret scanner.
const (
	placeholderBasicUser = "placeholder-user"
	placeholderBasicPass = "placeholder-pass"
)

func basicAuthHeader(user, pass string) string {
	return "Basic " + base64.StdEncoding.EncodeToString([]byte(user+":"+pass))
}

func newTestHandler(t *testing.T, cfg Config) (http.Handler, *recordingTransport) {
	t.Helper()
	upstream := &recordingTransport{}
	if cfg.Authenticator == nil {
		cfg.Authenticator = shellCaller
	}
	if cfg.Upstream == nil {
		cfg.Upstream = upstream
	}
	if cfg.Policy.Mode == "" {
		cfg.Policy = Policy{Mode: ModeReadOnlyWithDryRun, RedactSecrets: true}
	}
	if cfg.Logger == nil {
		cfg.Logger = slog.New(slog.DiscardHandler)
	}
	h, err := NewHandler(cfg)
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	return h, upstream
}

func serve(h http.Handler, req *http.Request) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func decodeStatus(t *testing.T, rec *httptest.ResponseRecorder) metav1.Status {
	t.Helper()
	if ct := rec.Header().Get(headerContentType); ct != contentTypeJSON {
		t.Errorf("Content-Type = %q, want %q", ct, contentTypeJSON)
	}
	var s metav1.Status
	if err := json.Unmarshal(rec.Body.Bytes(), &s); err != nil {
		t.Fatalf("body is not a Status: %v: %s", err, rec.Body.String())
	}
	if s.Kind != statusKind || s.APIVersion != statusAPIVersion || s.Status != metav1.StatusFailure {
		t.Errorf("Status envelope = %+v", s)
	}
	if int(s.Code) != rec.Code {
		t.Errorf("Status.Code = %d, response code %d", s.Code, rec.Code)
	}
	return s
}

func TestNewHandlerValidatesConfig(t *testing.T) {
	ok := Config{Authenticator: shellCaller, Upstream: &recordingTransport{}, Policy: Policy{Mode: ModeReadOnly}}
	if _, err := NewHandler(ok); err != nil {
		t.Fatalf("NewHandler(valid) = %v", err)
	}
	for name, mutate := range map[string]func(*Config){
		"no authenticator": func(c *Config) { c.Authenticator = nil },
		"no upstream":      func(c *Config) { c.Upstream = nil },
		"no mode":          func(c *Config) { c.Policy.Mode = "" },
		"unknown mode":     func(c *Config) { c.Policy.Mode = "READ-ONLY" },
		"negative cap":     func(c *Config) { c.MaxInFlight = -1 },
		"bad default ID":   func(c *Config) { c.DefaultClusterID = "bad$id" },
		"bad UA suffix":    func(c *Config) { c.UserAgentSuffix = "bad\r\nsuffix" },
	} {
		cfg := ok
		mutate(&cfg)
		if _, err := NewHandler(cfg); err == nil {
			t.Errorf("%s: NewHandler accepted the config", name)
		}
	}
}

func TestHandlerAuthentication(t *testing.T) {
	for name, auth := range map[string]staticAuthenticator{
		"error":     {err: errors.New("token expired")},
		"no caller": {},
	} {
		t.Run(name, func(t *testing.T) {
			h, upstream := newTestHandler(t, Config{Authenticator: auth})
			rec := serve(h, httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil))
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("code = %d, want 401", rec.Code)
			}
			if s := decodeStatus(t, rec); s.Reason != metav1.StatusReasonUnauthorized || s.Message != authFailedMessage {
				t.Errorf("Status = %q %q, want the fixed message", s.Reason, s.Message)
			}
			if upstream.calls != 0 {
				t.Error("an unauthenticated request reached the upstream")
			}
		})
	}
}

func TestHandlerRoutes(t *testing.T) {
	tests := []struct {
		name, target, wantCluster, wantPath, wantQuery string
	}{
		{"prefix", "/clusters/" + gkeFleet + "/api/v1/namespaces/kube-system/pods?limit=5", gkeFleet, "/api/v1/namespaces/kube-system/pods", "limit=5"},
		{"in-cluster prefix", "/clusters/in-cluster/apis/apps/v1/deployments?limit=5", InClusterID, "/apis/apps/v1/deployments", "limit=5"},
		{"metrics in-cluster prefix", "/clusters/in-cluster/metrics", InClusterID, "/metrics", ""},
		{"metrics cluster prefix", "/clusters/" + gkeFleet + "/metrics", gkeFleet, "/metrics", ""},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			h, upstream := newTestHandler(t, Config{})
			rec := serve(h, httptest.NewRequest(http.MethodGet, tc.target, nil))
			if rec.Code != http.StatusOK {
				t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
			}
			if upstream.clusterID != tc.wantCluster {
				t.Errorf("cluster = %q, want %q", upstream.clusterID, tc.wantCluster)
			}
			if upstream.req.URL.Path != tc.wantPath || upstream.req.URL.RawQuery != tc.wantQuery {
				t.Errorf("upstream URL = %q, want path=%q query=%q", upstream.req.URL.String(), tc.wantPath, tc.wantQuery)
			}
			if upstream.req.Host != "" {
				t.Errorf("upstream Host = %q, want it left to the transport", upstream.req.Host)
			}
		})
	}
}

// A request with no /clusters/<id> prefix is refused, not routed to some default
// cluster: kubectl before 1.34 drops the kubeconfig server's base path on `get --raw`
// (#4739), and a default answered that fleet read with the host cluster's data and no
// error. The refusal says what's wrong, and nothing reaches an upstream.
func TestHandlerRefusesAPathWithNoCluster(t *testing.T) {
	h, upstream := newTestHandler(t, Config{})
	for _, target := range []string{"/api/v1/pods", "/apis/metrics.k8s.io/v1beta1/nodes", "/version", "/"} {
		rec := serve(h, httptest.NewRequest(http.MethodGet, target, nil))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: code = %d, want 400", target, rec.Code)
			continue
		}
		if s := decodeStatus(t, rec); !strings.Contains(s.Message, "/clusters/<context>") {
			t.Errorf("%s: message = %q, want it to name /clusters/<context>", target, s.Message)
		}
	}
	if upstream.calls != 0 {
		t.Errorf("%d requests with no cluster reached an upstream", upstream.calls)
	}
}

func TestHandlerRoutesBarePathsToDefaultClusterID(t *testing.T) {
	metrics := NewMetrics()
	h, upstream := newTestHandler(t, Config{
		DefaultClusterID: InClusterID,
		Policy:           Policy{Mode: ModeReadOnlyWithDryRun, RedactSecrets: true, DenyStreaming: true},
		Metrics:          metrics,
	})

	for _, tc := range []struct {
		target, wantCluster, wantPath string
	}{
		{"/api/v1/namespaces/default/pods", InClusterID, "/api/v1/namespaces/default/pods"},
		{"/clusters/in-cluster/api/v1/namespaces/default/pods", InClusterID, "/api/v1/namespaces/default/pods"},
		{"/clusters/" + gkeFleet + "/api/v1/pods", gkeFleet, "/api/v1/pods"},
		{"/metrics", InClusterID, "/metrics"},
		{"/version", InClusterID, "/version"},
	} {
		rec := serve(h, httptest.NewRequest(http.MethodGet, tc.target, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("%s: code = %d: %s", tc.target, rec.Code, rec.Body.String())
		}
		if upstream.clusterID != tc.wantCluster || upstream.req.URL.Path != tc.wantPath {
			t.Errorf("%s: got (%q, %q), want (%q, %q)", tc.target, upstream.clusterID, upstream.req.URL.Path, tc.wantCluster, tc.wantPath)
		}
	}

	callsBefore := upstream.calls
	for _, tc := range []struct {
		target   string
		wantCode int
	}{
		{"/api/v1/namespaces/default/pods?watch=true", http.StatusForbidden},
		{"/api/v1/watch/namespaces/default/pods", http.StatusForbidden},
		{"/api/v1/namespaces/default/pods/p/log?follow=true", http.StatusForbidden},
		{"/api/v1/namespaces/%2e%2e/secrets", http.StatusBadRequest},
	} {
		rec := serve(h, httptest.NewRequest(http.MethodGet, tc.target, nil))
		if rec.Code != tc.wantCode {
			t.Errorf("%s: code = %d, want %d", tc.target, rec.Code, tc.wantCode)
		}
	}
	if upstream.calls != callsBefore {
		t.Errorf("refused requests reached upstream (%d -> %d)", callsBefore, upstream.calls)
	}

	exposition := scrapeMetricsText(t, metrics)
	for _, want := range []string{
		`kubeagents_kube_proxy_rejected_requests_total{mode="read-only-dry-run",reason="streaming_blocked",resource="pods",subresource="none",verb="watch"} 2`,
		`kubeagents_kube_proxy_rejected_requests_total{mode="read-only-dry-run",reason="streaming_blocked",resource="pods",subresource="log",verb="get"} 1`,
	} {
		if !strings.Contains(exposition, want) {
			t.Errorf("metrics missing %q\n%s", want, exposition)
		}
	}
}

func TestHandlerRefusals(t *testing.T) {
	tests := []struct {
		name, method, target string
		wantCode             int
		wantReason           metav1.StatusReason
	}{
		{"invalid path", http.MethodGet, "/clusters/in-cluster/api/v1/namespaces/%2e%2e/secrets", http.StatusBadRequest, metav1.StatusReasonBadRequest},
		{"invalid cluster", http.MethodGet, "/clusters/bad$id/api/v1/pods", http.StatusBadRequest, metav1.StatusReasonBadRequest},
		{"write without dry run", http.MethodPost, "/clusters/in-cluster/api/v1/namespaces/default/configmaps", http.StatusForbidden, metav1.StatusReasonForbidden},
		{"exec", http.MethodPost, "/clusters/in-cluster/api/v1/namespaces/default/pods/p/exec?command=sh", http.StatusForbidden, metav1.StatusReasonForbidden},
		{"non-discovery path", http.MethodGet, "/clusters/in-cluster/debug/pprof", http.StatusForbidden, metav1.StatusReasonForbidden},
		{"POST to /metrics", http.MethodPost, "/clusters/in-cluster/metrics", http.StatusForbidden, metav1.StatusReasonForbidden},
		{"unclassifiable path", http.MethodGet, "/clusters/in-cluster/api/v1/watch", http.StatusBadRequest, metav1.StatusReasonBadRequest},
		{"read verb with DELETE", http.MethodDelete, "/clusters/in-cluster/api/v1/watch/namespaces/default/pods", http.StatusForbidden, metav1.StatusReasonForbidden},
		{"read verb with POST", http.MethodPost, "/clusters/in-cluster/apis/example.com/v1/watch/namespaces/default/widgets", http.StatusForbidden, metav1.StatusReasonForbidden},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			h, upstream := newTestHandler(t, Config{})
			rec := serve(h, httptest.NewRequest(tc.method, tc.target, nil))
			if rec.Code != tc.wantCode {
				t.Fatalf("code = %d, want %d: %s", rec.Code, tc.wantCode, rec.Body.String())
			}
			s := decodeStatus(t, rec)
			if s.Reason != tc.wantReason || !strings.HasPrefix(s.Message, "kube-proxy ") {
				t.Errorf("Status = %q %q", s.Reason, s.Message)
			}
			if upstream.calls != 0 {
				t.Error("a refused request reached the upstream")
			}
		})
	}
}

func TestHandlerDropsAbsoluteURLAuthority(t *testing.T) {
	h, upstream := newTestHandler(t, Config{})
	rec := serve(h, httptest.NewRequest(http.MethodGet, "http://user:pw@attacker.example/clusters/in-cluster/api/v1/pods?limit=5", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
	}
	u := upstream.req.URL
	if u.Scheme != "" || u.Host != "" || u.User != nil || u.Path != "/api/v1/pods" || u.RawQuery != "limit=5" {
		t.Errorf("upstream URL = %#v, want only the path and query", u)
	}
}

func TestHandlerForwardsDryRunWrite(t *testing.T) {
	h, upstream := newTestHandler(t, Config{})
	const body = `{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"c"}}`
	rec := serve(h, httptest.NewRequest(http.MethodPost, "/clusters/in-cluster/api/v1/namespaces/default/configmaps?dryRun=All", strings.NewReader(body)))
	if rec.Code != http.StatusOK {
		t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
	}
	if upstream.req.Method != http.MethodPost || upstream.req.URL.RawQuery != "dryRun=All" || upstream.body != body {
		t.Errorf("upstream got %s %s with body %q", upstream.req.Method, upstream.req.URL, upstream.body)
	}
}

func TestHandlerStripsCallerHeaders(t *testing.T) {
	h, upstream := newTestHandler(t, Config{})
	req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/namespaces/default/pods", nil)
	for k, v := range map[string]string{
		"Authorization":          "Bearer sandbox-token",
		"Proxy-Authorization":    basicAuthHeader(placeholderBasicUser, placeholderBasicPass),
		"Cookie":                 "session=s",
		"Audit-ID":               "forged",
		"Sec-WebSocket-Protocol": "base64url.bearer.authorization.k8s.io.dG9rZW4, v5.channel.k8s.io",
		"Impersonate-User":       "cluster-admin",
		"Impersonate-Group":      "system:masters",
		"Impersonate-Uid":        "1",
		"Impersonate-Extra-Foo":  "bar",
		"X-Remote-User":          "admin",
		"X-Remote-Group":         "system:masters",
		"Forwarded":              "for=10.0.0.1",
		"X-Forwarded-For":        "10.0.0.1",
		"X-Forwarded-Host":       "attacker.example",
		"X-Forwarded-Proto":      "https",
		"X-Real-Ip":              "10.0.0.2",
		"Connection":             "X-Hop",
		"X-Hop":                  "1",
		"User-Agent":             "kubectl/v1.37.0",
		"Accept":                 contentTypeJSON,
	} {
		req.Header.Set(k, v)
	}
	if rec := serve(h, req); rec.Code != http.StatusOK {
		t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
	}
	// Only these reach the upstream, so a header added above without a decision fails here.
	want := map[string]bool{"User-Agent": true, "Accept": true, "Sec-Websocket-Protocol": true}
	for k := range upstream.req.Header {
		if !want[k] {
			t.Errorf("%s reached the upstream: %q", k, upstream.req.Header.Values(k))
		}
	}
	for k := range want {
		if upstream.req.Header.Get(k) == "" {
			t.Errorf("%s was dropped", k)
		}
	}
	if got := upstream.req.Header.Get("Sec-WebSocket-Protocol"); got != "v5.channel.k8s.io" {
		t.Errorf("upstream Sec-WebSocket-Protocol = %q, want the bearer entry dropped", got)
	}
}

func TestHandlerUpgrade(t *testing.T) {
	const target = "/clusters/in-cluster/api/v1/namespaces/default/pods/p/exec?command=sh"
	newReq := func() *http.Request {
		req := httptest.NewRequest(http.MethodPost, target, nil)
		req.Header.Set("Upgrade", "SPDY/3.1")
		req.Header.Set("Connection", "Upgrade")
		return req
	}

	h, upstream := newTestHandler(t, Config{Policy: Policy{Mode: ModeReadWrite, AllowUpgradeSubresources: true}})
	if rec := serve(h, newReq()); rec.Code != http.StatusOK {
		t.Fatalf("opted-in exec: code = %d: %s", rec.Code, rec.Body.String())
	}
	if got := upstream.req.Header.Get("Upgrade"); got != "SPDY/3.1" {
		t.Errorf("upstream Upgrade = %q, want SPDY/3.1", got)
	}
	if got := upstream.req.Header.Get("Connection"); !strings.EqualFold(got, "upgrade") {
		t.Errorf("upstream Connection = %q, want Upgrade", got)
	}

	h, upstream = newTestHandler(t, Config{Policy: Policy{Mode: ModeReadWrite}})
	if rec := serve(h, newReq()); rec.Code != http.StatusForbidden {
		t.Errorf("exec without the opt-in: code = %d, want 403", rec.Code)
	}
	if upstream.calls != 0 {
		t.Error("a refused upgrade reached the upstream")
	}
}

func TestHandlerMaxInFlight(t *testing.T) {
	const blockedPath = "/api/v1/pods"
	entered, gate := make(chan struct{}), make(chan struct{})
	// release frees the held request on a failed assertion too, so its goroutine does not leak.
	release := sync.OnceFunc(func() { close(gate) })
	t.Cleanup(release)
	upstream := &fakeUpstream{handler: func(_ string, req *http.Request) (*http.Response, error) {
		if req.URL.Path == blockedPath {
			close(entered)
			<-gate
		}
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": []string{contentTypeJSON}},
			Body:       io.NopCloser(strings.NewReader(`{"kind":"PodList","apiVersion":"v1","items":[]}`)),
		}, nil
	}}
	metrics := NewMetrics()
	h, _ := newTestHandler(t, Config{Upstream: upstream, Metrics: metrics, MaxInFlight: 1})
	get := func(path string) *httptest.ResponseRecorder {
		return serve(h, httptest.NewRequest(http.MethodGet, "/clusters/"+gkeHost+path, nil))
	}

	held := make(chan *httptest.ResponseRecorder, 1)
	go func() { held <- get(blockedPath) }()
	<-entered

	rec := get("/api/v1/namespaces")
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("over the cap: code = %d, want 429", rec.Code)
	}
	if got := rec.Header().Get(headerRetryAfter); got != retryAfterSeconds {
		t.Errorf("Retry-After = %q, want %q", got, retryAfterSeconds)
	}
	if s := decodeStatus(t, rec); s.Reason != metav1.StatusReasonTooManyRequests {
		t.Errorf("reason = %q, want TooManyRequests", s.Reason)
	}
	if want := `outcome="throttled",resource="namespaces",status_code="429"`; !strings.Contains(scrapeMetricsText(t, metrics), want) {
		t.Errorf("metrics lack %q", want)
	}
	// The held request has the one slot; the refused one took none and is counted as refused
	// by the shared cap, beside the throttled outcome above and not as a rejection.
	for _, want := range []string{
		"kubeagents_kube_proxy_in_flight_slots_in_use 1\n",
		"kubeagents_kube_proxy_in_flight_slots_capacity 1\n",
		"kubeagents_kube_proxy_long_running_requests 0\n",
		"kubeagents_kube_proxy_in_flight_slots_refused_total 1\n",
		`kubeagents_kube_proxy_requests_total{dry_run="false",mode="read-only-dry-run",outcome="throttled",resource="namespaces",status_code="429",subresource="none",verb="list"} 1` + "\n",
	} {
		if exposition := scrapeMetricsText(t, metrics); !strings.Contains(exposition, want) {
			t.Errorf("metrics lack %q\n%s", want, exposition)
		}
	}
	if exposition := scrapeMetricsText(t, metrics); strings.Contains(exposition, rejectedRequestsTotalName+"{") {
		t.Errorf("the shared cap's 429 was counted as a rejection:\n%s", exposition)
	}
	for name, path := range map[string]string{
		"watch": "/api/v1/namespaces?watch=true",
		"log":   "/api/v1/namespaces/default/pods/web/log",
	} {
		if rec := get(path); rec.Code != http.StatusOK {
			t.Errorf("%s over the cap: code = %d, want 200: long-running requests take no slot", name, rec.Code)
		}
	}
	write := httptest.NewRequest(http.MethodPost, "/clusters/"+gkeHost+"/api/v1/namespaces/default/configmaps", strings.NewReader(`{}`))
	if rec := serve(h, write); rec.Code != http.StatusForbidden {
		t.Errorf("refused write over the cap: code = %d, want 403: the policy answers before the cap", rec.Code)
	}

	release()
	if rec := <-held; rec.Code != http.StatusOK {
		t.Fatalf("held request: code = %d, want 200", rec.Code)
	}
	if want := "kubeagents_kube_proxy_in_flight_slots_in_use 0\n"; !strings.Contains(scrapeMetricsText(t, metrics), want) {
		t.Errorf("metrics lack %q after the held request finished", want)
	}
	if rec := get("/api/v1/namespaces"); rec.Code != http.StatusOK {
		t.Errorf("after the held request finished: code = %d, want 200", rec.Code)
	}
}

func TestHandlerUpstreamError(t *testing.T) {
	upstream := &recordingTransport{err: errors.New("dial tcp: i/o timeout")}
	h, _ := newTestHandler(t, Config{Upstream: upstream})
	rec := serve(h, httptest.NewRequest(http.MethodGet, "/clusters/"+gkeHost+"/api/v1/pods", nil))
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("code = %d, want 502", rec.Code)
	}
	if s := decodeStatus(t, rec); !strings.Contains(s.Message, gkeHost) || strings.Contains(s.Message, "i/o timeout") {
		t.Errorf("message = %q, want the cluster without the transport error", s.Message)
	}
}

func TestSanitizeRequestHeaders(t *testing.T) {
	tests := []struct {
		name            string
		in              http.Header
		preserveUpgrade bool
		want            http.Header
	}{
		{
			name: "drops what Connection names, then Connection",
			in:   http.Header{"Connection": {"X-A, x-b", "X-C"}, "X-A": {"1"}, "X-B": {"1"}, "X-C": {"1"}, "Accept": {"a"}},
			want: http.Header{"Accept": {"a"}},
		},
		{
			name: "drops Upgrade by default",
			in:   http.Header{"Connection": {"Upgrade"}, "Upgrade": {"websocket"}},
			want: http.Header{},
		},
		{
			name:            "keeps an admitted upgrade and drops the rest Connection names",
			in:              http.Header{"Connection": {"Upgrade, X-A"}, "Upgrade": {"websocket"}, "X-A": {"1"}},
			preserveUpgrade: true,
			want:            http.Header{"Connection": {"Upgrade"}, "Upgrade": {"websocket"}},
		},
		{
			name:            "no Connection: Upgrade without an Upgrade header",
			in:              http.Header{"Connection": {"Upgrade"}},
			preserveUpgrade: true,
			want:            http.Header{},
		},
		{
			name: "drops bearer subprotocols and keeps the rest",
			in: http.Header{"Sec-WebSocket-Protocol": {
				"Base64url.Bearer.Authorization.K8s.Io.dG9rZW4, v5.channel.k8s.io",
				"base64url.bearer.authorization.k8s.io.eA, channel.k8s.io",
			}},
			want: http.Header{"Sec-WebSocket-Protocol": {"v5.channel.k8s.io, channel.k8s.io"}},
		},
		{
			name: "drops a header of only bearer subprotocols",
			in:   http.Header{"Sec-WebSocket-Protocol": {"base64url.bearer.authorization.k8s.io.dG9rZW4"}},
			want: http.Header{},
		},
		{
			name: "drops credentials and identity headers in any case",
			in:   http.Header{"Authorization": {"a"}, "IMPERSONATE-USER": {"u"}, "x-remote-extra-scopes": {"s"}, "User-Agent": {"k"}},
			want: http.Header{"User-Agent": {"k"}},
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			sanitizeRequestHeaders(tc.in, nil, tc.preserveUpgrade)
			if len(tc.in) != len(tc.want) {
				t.Fatalf("headers = %v, want %v", tc.in, tc.want)
			}
			for k, v := range tc.want {
				if got := strings.Join(tc.in.Values(k), ","); got != strings.Join(v, ",") {
					t.Errorf("%s = %q, want %q", k, got, strings.Join(v, ","))
				}
			}
		})
	}
}

func TestWriteStatusClampsCode(t *testing.T) {
	rec := httptest.NewRecorder()
	writeStatus(rec, 0, metav1.StatusReasonInternalError, "m")
	if rec.Code != http.StatusInternalServerError {
		t.Errorf("code = %d, want 500", rec.Code)
	}
	decodeStatus(t, rec)
}

func TestProxyBufferPool(t *testing.T) {
	pool := &proxyBufferPool{}

	b := pool.Get()
	if len(b) != proxyBufferSize || cap(b) != proxyBufferSize {
		t.Fatalf("Get() len=%d cap=%d, want %d", len(b), cap(b), proxyBufferSize)
	}

	// Put ignores nil, undersized, and oversized buffers and accepts resliced buffers
	// whose capacity matches proxyBufferSize.
	pool.Put(nil)
	pool.Put(make([]byte, 128))
	pool.Put(make([]byte, proxyBufferSize+1))
	pool.Put(b[:0])

	reused := pool.Get()
	if len(reused) != proxyBufferSize || cap(reused) != proxyBufferSize {
		t.Fatalf("second Get() len=%d cap=%d, want %d", len(reused), cap(reused), proxyBufferSize)
	}
	pool.Put(reused)

	const workers = 16
	const iters = 100
	var wg sync.WaitGroup
	wg.Add(workers)
	for range workers {
		go func() {
			defer wg.Done()
			for range iters {
				buf := pool.Get()
				if len(buf) != proxyBufferSize {
					t.Errorf("concurrent Get() len=%d, want %d", len(buf), proxyBufferSize)
				}
				buf[0] = 1
				buf[len(buf)-1] = 2
				pool.Put(buf)
			}
		}()
	}
	wg.Wait()
}

type flushNotifyingWriter struct {
	mu      sync.Mutex
	header  http.Header
	code    int
	buf     bytes.Buffer
	flushed chan string
}

func (w *flushNotifyingWriter) Header() http.Header {
	if w.header == nil {
		w.header = make(http.Header)
	}
	return w.header
}

func (w *flushNotifyingWriter) WriteHeader(code int) {
	w.mu.Lock()
	w.code = code
	w.mu.Unlock()
}

func (w *flushNotifyingWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	if w.code == 0 {
		w.code = http.StatusOK
	}
	n, err := w.buf.Write(p)
	w.mu.Unlock()
	return n, err
}

func (w *flushNotifyingWriter) Flush() {
	w.mu.Lock()
	snapshot := w.buf.String()
	w.mu.Unlock()
	if snapshot == "" {
		return
	}
	select {
	case w.flushed <- snapshot:
	default:
	}
}

func TestHandlerReverseProxyBufferPoolPreservesStreamingAndCopySemantics(t *testing.T) {
	t.Run("watch flushes chunks immediately before EOF", func(t *testing.T) {
		pr, pw := io.Pipe()
		t.Cleanup(func() { _ = pw.Close() })

		h, _ := newTestHandler(t, Config{
			Upstream: &fakeUpstream{
				handler: func(_ string, req *http.Request) (*http.Response, error) {
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          pr,
						ContentLength: -1,
						Request:       req,
					}, nil
				},
			},
		})
		if h.(*handler).proxy.BufferPool == nil {
			t.Fatalf("ReverseProxy.BufferPool is nil, want proxyBufferPool")
		}

		fw := &flushNotifyingWriter{flushed: make(chan string, 4)}
		done := make(chan struct{})
		go func() {
			defer close(done)
			h.ServeHTTP(fw, httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/namespaces/default/pods?watch=true", nil))
		}()

		const event1 = `{"type":"ADDED","object":{"metadata":{"name":"p1"}}}` + "\n"
		if _, err := pw.Write([]byte(event1)); err != nil {
			t.Fatalf("write event1: %v", err)
		}
		var gotSoFar string
		select {
		case gotSoFar = <-fw.flushed:
		case <-time.After(5 * time.Second):
			t.Fatalf("watch chunk did not flush immediately before EOF")
		}
		if gotSoFar != event1 {
			t.Fatalf("flushed watch data = %q, want %q", gotSoFar, event1)
		}

		const event2 = `{"type":"MODIFIED","object":{"metadata":{"name":"p1"}}}` + "\n"
		if _, err := pw.Write([]byte(event2)); err != nil {
			t.Fatalf("write event2: %v", err)
		}
		if err := pw.Close(); err != nil {
			t.Fatalf("close watch pipe: %v", err)
		}
		<-done

		fw.mu.Lock()
		gotAll := fw.buf.String()
		fw.mu.Unlock()
		if gotAll != event1+event2 {
			t.Fatalf("full watch body = %q, want %q", gotAll, event1+event2)
		}
	})

	t.Run("multi-buffer body transfer stays intact across concurrent requests", func(t *testing.T) {
		payload := bytes.Repeat([]byte("0123456789abcdef"), (3*proxyBufferSize)/16+7)
		h, _ := newTestHandler(t, Config{
			Upstream: &fakeUpstream{
				handler: func(_ string, req *http.Request) (*http.Response, error) {
					return &http.Response{
						StatusCode:    http.StatusOK,
						Header:        http.Header{headerContentType: []string{contentTypeJSON}},
						Body:          io.NopCloser(bytes.NewReader(payload)),
						ContentLength: int64(len(payload)),
						Request:       req,
					}, nil
				},
			},
		})

		const workers = 8
		var wg sync.WaitGroup
		wg.Add(workers)
		for range workers {
			go func() {
				defer wg.Done()
				rec := serve(h, httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil))
				if rec.Code != http.StatusOK {
					t.Errorf("code = %d, want 200", rec.Code)
					return
				}
				if !bytes.Equal(rec.Body.Bytes(), payload) {
					t.Errorf("body len=%d differs from expected len=%d", rec.Body.Len(), len(payload))
				}
			}()
		}
		wg.Wait()
	})
}

func TestValidateUserAgentSuffix(t *testing.T) {
	for _, valid := range []string{
		"",
		"my-proxy/0.53.0",
		"my-proxy/dev (daemon)",
		strings.Repeat("a", maxUserAgentSuffixBytes),
	} {
		if err := ValidateUserAgentSuffix(valid); err != nil {
			t.Errorf("ValidateUserAgentSuffix(%q) = %v, want nil", valid, err)
		}
	}
	for _, invalid := range []string{
		" leading-space",
		"trailing-space ",
		"bad\r\nheader",
		"bad\nline",
		"bad\ttab",
		"bad\x00nul",
		"bad\x7fdel",
		"non-ascii-\u00e9",
		strings.Repeat("a", maxUserAgentSuffixBytes+1),
	} {
		if err := ValidateUserAgentSuffix(invalid); err == nil {
			t.Errorf("ValidateUserAgentSuffix(%q) = nil, want an error", invalid)
		}
	}
}

func TestHandlerUserAgentSuffix(t *testing.T) {
	const (
		kubectlUA = "kubectl/v1.36.4 (linux/amd64) kubernetes/bb826b1"
		suffix    = "my-proxy/1.2.3"
	)

	t.Run("unset leaves caller User-Agent unchanged", func(t *testing.T) {
		h, upstream := newTestHandler(t, Config{})
		req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil)
		req.Header.Set("User-Agent", kubectlUA)
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
		}
		if got := upstream.req.Header.Get("User-Agent"); got != kubectlUA {
			t.Errorf("upstream User-Agent = %q, want %q", got, kubectlUA)
		}
	})

	t.Run("appends suffix preserving leading kubectl token and incoming audit User-Agent", func(t *testing.T) {
		audit := &recordingSink{}
		h, upstream := newTestHandler(t, Config{UserAgentSuffix: suffix, Audit: audit})
		req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil)
		req.Header.Set("User-Agent", kubectlUA)
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
		}
		want := kubectlUA + " " + suffix
		if got := upstream.req.Header.Get("User-Agent"); got != want {
			t.Errorf("upstream User-Agent = %q, want %q", got, want)
		}
		if len(audit.events) != 1 || audit.events[0].UserAgent != kubectlUA {
			t.Errorf("audit UserAgent = %+v, want incoming %q", audit.events, kubectlUA)
		}
	})

	t.Run("sets suffix when caller omits or blanks User-Agent or strips it via Connection", func(t *testing.T) {
		h, upstream := newTestHandler(t, Config{UserAgentSuffix: suffix})
		for name, mutate := range map[string]func(*http.Request){
			"absent":         func(r *http.Request) { r.Header.Del("User-Agent") },
			"nil header map": func(r *http.Request) { r.Header = nil },
			"whitespace":     func(r *http.Request) { r.Header.Set("User-Agent", "   ") },
			"connection strip": func(r *http.Request) {
				r.Header.Set("User-Agent", kubectlUA)
				r.Header.Set("Connection", "User-Agent")
			},
		} {
			req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil)
			mutate(req)
			if rec := serve(h, req); rec.Code != http.StatusOK {
				t.Fatalf("%s: code = %d: %s", name, rec.Code, rec.Body.String())
			}
			if got := upstream.req.Header.Get("User-Agent"); got != suffix {
				t.Errorf("%s: upstream User-Agent = %q, want %q", name, got, suffix)
			}
		}
	})

	t.Run("avoids duplicating exact segment while appending on partial substring match", func(t *testing.T) {
		h, upstream := newTestHandler(t, Config{UserAgentSuffix: suffix})
		for _, tc := range []struct {
			name, in, want string
		}{
			{"already present at end", kubectlUA + " " + suffix, kubectlUA + " " + suffix},
			{"already present in middle", kubectlUA + " " + suffix + " extra/1.0", kubectlUA + " " + suffix + " extra/1.0"},
			{"exact match", suffix, suffix},
			{"prefix substring only", "other-" + suffix, "other-" + suffix + " " + suffix},
			{"suffix substring only", suffix + "-beta", suffix + "-beta " + suffix},
		} {
			req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil)
			req.Header.Set("User-Agent", tc.in)
			if rec := serve(h, req); rec.Code != http.StatusOK {
				t.Fatalf("%s: code = %d: %s", tc.name, rec.Code, rec.Body.String())
			}
			if got := upstream.req.Header.Get("User-Agent"); got != tc.want {
				t.Errorf("%s: upstream User-Agent = %q, want %q", tc.name, got, tc.want)
			}
		}
	})

	t.Run("handles non-canonical User-Agent header keys deterministically", func(t *testing.T) {
		h, upstream := newTestHandler(t, Config{UserAgentSuffix: suffix})
		req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/api/v1/pods", nil)
		req.Header["user-agent"] = []string{kubectlUA}
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
		}
		want := kubectlUA + " " + suffix
		if got := upstream.req.Header.Values("User-Agent"); len(got) != 1 || got[0] != want {
			t.Errorf("upstream User-Agent values = %q, want [%q]", got, want)
		}
		if _, hasLower := upstream.req.Header["user-agent"]; hasLower {
			t.Errorf("non-canonical user-agent key remained in upstream headers: %v", upstream.req.Header)
		}
	})

	t.Run("stamps suffix on opted-in upgrade requests", func(t *testing.T) {
		h, upstream := newTestHandler(t, Config{
			Policy:          Policy{Mode: ModeReadWrite, AllowUpgradeSubresources: true},
			UserAgentSuffix: suffix,
		})
		req := httptest.NewRequest(http.MethodPost, "/clusters/in-cluster/api/v1/namespaces/default/pods/p/exec?command=sh", nil)
		req.Header.Set("Upgrade", "SPDY/3.1")
		req.Header.Set("Connection", "Upgrade")
		req.Header.Set("User-Agent", kubectlUA)
		if rec := serve(h, req); rec.Code != http.StatusOK {
			t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
		}
		want := kubectlUA + " " + suffix
		if got := upstream.req.Header.Get("User-Agent"); got != want {
			t.Errorf("upstream upgrade User-Agent = %q, want %q", got, want)
		}
	})
}
