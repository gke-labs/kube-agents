package k8sapiproxy

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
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

// errTestDial is what a dialedCluster that is down fails its dials with.
var errTestDial = errors.New("dial tcp 192.0.2.1:443: connect: connection refused")

const (
	// testPooledHeader on a request sends it over a dialedCluster's keep-alive transport.
	testPooledHeader = "X-Test-Pooled"
	// testUnmarkedHeader on a request sends it as pkg/upstream sends an upgrade: through a
	// plain round trip, whose failed dial is not reported as a connect failure.
	testUnmarkedHeader = "X-Test-Unmarked"
	// testConnectFailureTTL is the window the fail-fast tests turn on.
	testConnectFailureTTL = 5 * time.Second
)

// dialedCluster is one cluster behind a dialingUpstream: a server that answers when a dial
// is let through, and a count of the dials net/http asked for. Its fresh transport keeps no
// connection, so a request sent through it dials exactly once; its pooled one reuses the
// connection of the request before.
type dialedCluster struct {
	server        *httptest.Server
	addr          string
	fresh, pooled *http.Transport
	dials         atomic.Int32
	served        atomic.Int32
	// down fails the dial, as a cluster that refuses the connection does.
	down atomic.Bool
	// status is what the server answers with; zero is 200.
	status atomic.Int32

	mu      sync.Mutex
	gate    chan struct{}
	arrived chan struct{}
	// holdEvery keeps gate for every dial, not only the next.
	holdEvery bool
	// stall, when set, holds the next request the server gets before it answers.
	stall   chan struct{}
	stalled chan struct{}
}

// holdNext makes the next dial wait: arrived receives when it is waiting, and release lets
// it carry on. The dials after it are not held.
func (c *dialedCluster) holdNext(t *testing.T) (arrived <-chan struct{}, release func()) {
	t.Helper()
	gate, waiting := make(chan struct{}), make(chan struct{}, 1)
	c.mu.Lock()
	c.gate, c.arrived = gate, waiting
	c.mu.Unlock()
	release = sync.OnceFunc(func() { close(gate) })
	t.Cleanup(release)
	return waiting, release
}

// holdAll makes every dial wait until release: arrived receives once for each, up to n.
func (c *dialedCluster) holdAll(t *testing.T, n int) (arrived <-chan struct{}, release func()) {
	t.Helper()
	gate, waiting := make(chan struct{}), make(chan struct{}, n)
	c.mu.Lock()
	c.gate, c.arrived, c.holdEvery = gate, waiting, true
	c.mu.Unlock()
	release = sync.OnceFunc(func() {
		c.mu.Lock()
		c.gate, c.holdEvery = nil, false
		c.mu.Unlock()
		close(gate)
	})
	t.Cleanup(release)
	return waiting, release
}

// stallNext makes the server hold the next request it gets, connected and unanswered:
// stalled receives when it has the request, and release lets it answer.
func (c *dialedCluster) stallNext(t *testing.T) (stalled <-chan struct{}, release func()) {
	t.Helper()
	stall, holding := make(chan struct{}), make(chan struct{}, 1)
	c.mu.Lock()
	c.stall, c.stalled = stall, holding
	c.mu.Unlock()
	release = sync.OnceFunc(func() { close(stall) })
	t.Cleanup(release)
	return holding, release
}

func (c *dialedCluster) dial(ctx context.Context, network, _ string) (net.Conn, error) {
	c.dials.Add(1)
	c.mu.Lock()
	gate, arrived := c.gate, c.arrived
	if !c.holdEvery {
		c.gate = nil
	}
	c.mu.Unlock()
	if gate != nil {
		arrived <- struct{}{}
		select {
		case <-gate:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	if c.down.Load() {
		return nil, errTestDial
	}
	return (&net.Dialer{}).DialContext(ctx, network, c.addr)
}

// dialingUpstream is an UpstreamTransport over net/http, as pkg/upstream's are.
type dialingUpstream struct {
	clusters map[string]*dialedCluster
	// next, when set, runs once in place of the start of the next round trip: its error
	// is the round trip's, and it may panic.
	next atomic.Pointer[func() error]
}

func newDialingUpstream(t *testing.T, clusterIDs ...string) *dialingUpstream {
	t.Helper()
	u := &dialingUpstream{clusters: make(map[string]*dialedCluster)}
	for _, id := range clusterIDs {
		c := &dialedCluster{}
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			c.served.Add(1)
			c.mu.Lock()
			stall, stalled := c.stall, c.stalled
			c.stall = nil
			c.mu.Unlock()
			if stall != nil {
				stalled <- struct{}{}
				<-stall
			}
			w.Header().Set(headerContentType, contentTypeJSON)
			if code := int(c.status.Load()); code != 0 {
				w.WriteHeader(code)
			}
			_, _ = io.WriteString(w, `{"kind":"PodList","apiVersion":"v1","items":[]}`)
		}))
		t.Cleanup(srv.Close)
		c.server, c.addr = srv, srv.Listener.Addr().String()
		c.fresh = &http.Transport{DialContext: c.dial, DisableKeepAlives: true}
		c.pooled = &http.Transport{DialContext: c.dial}
		t.Cleanup(c.pooled.CloseIdleConnections)
		u.clusters[id] = c
	}
	return u
}

func (u *dialingUpstream) RoundTripCluster(ctx context.Context, clusterID string, req *http.Request) (*http.Response, error) {
	c, ok := u.clusters[clusterID]
	if !ok {
		return nil, fmt.Errorf("cluster %q: no upstream", clusterID)
	}
	if next := u.next.Swap(nil); next != nil {
		if err := (*next)(); err != nil {
			return nil, err
		}
	}
	out := req.Clone(ctx)
	out.URL.Scheme, out.URL.Host = "http", c.addr
	out.Host, out.RequestURI = "", ""
	rt := c.fresh
	if out.Header.Get(testPooledHeader) != "" {
		rt = c.pooled
	}
	if out.Header.Get(testUnmarkedHeader) != "" {
		return rt.RoundTrip(out)
	}
	return RoundTripUpstream(rt, out)
}

// useFailFastClock puts h's connection-failure window on a clock the test advances.
func useFailFastClock(t *testing.T, h http.Handler) (advance func(time.Duration)) {
	t.Helper()
	return useConnectFailuresClock(h.(*handler).connectFailures)
}

func useConnectFailuresClock(c *connectFailures) (advance func(time.Duration)) {
	var mu sync.Mutex
	now := time.Now()
	c.now = func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return now
	}
	return func(d time.Duration) {
		mu.Lock()
		defer mu.Unlock()
		now = now.Add(d)
	}
}

func lastAuditEvent(t *testing.T, sink *recordingSink) AuditEvent {
	t.Helper()
	sink.mu.Lock()
	defer sink.mu.Unlock()
	if len(sink.events) == 0 {
		t.Fatal("no audit event recorded")
	}
	return sink.events[len(sink.events)-1]
}

func getPods(h http.Handler, clusterID string) *httptest.ResponseRecorder {
	return serve(h, httptest.NewRequest(http.MethodGet, "/clusters/"+clusterID+"/api/v1/pods", nil))
}

func getPodsPooled(h http.Handler, clusterID string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodGet, "/clusters/"+clusterID+"/api/v1/pods", nil)
	req.Header.Set(testPooledHeader, "1")
	return serve(h, req)
}

func failFastCount(n int) string {
	return fmt.Sprintf("kubeagents_kube_proxy_upstream_fail_fast_total %d\n", n)
}

// failFastHarness is a handler over one dialedCluster, with what the tests below check
// after each request to it.
type failFastHarness struct {
	t        *testing.T
	h        http.Handler
	upstream *dialingUpstream
	failures *connectFailures
	cluster  *dialedCluster
	sink     *recordingSink
	metrics  *Metrics
	advance  func(time.Duration)
}

func newFailFastHarness(t *testing.T, cfg Config) *failFastHarness {
	t.Helper()
	u := newDialingUpstream(t, gkeFleet, gkeHost)
	f := &failFastHarness{t: t, upstream: u, cluster: u.clusters[gkeFleet], sink: &recordingSink{}, metrics: NewMetrics()}
	cfg.Upstream, cfg.Audit, cfg.Metrics, cfg.ConnectFailureTTL = u, f.sink, f.metrics, testConnectFailureTTL
	f.h, _ = newTestHandler(t, cfg)
	f.failures = f.h.(*handler).connectFailures
	f.advance = useFailFastClock(t, f.h)
	return f
}

// dialled sends one request and checks that it reached the transport, which answered with
// code after dials dials in all.
func (f *failFastHarness) dialled(step string, code int, dials int32) *httptest.ResponseRecorder {
	f.t.Helper()
	return f.check(step, getPods(f.h, gkeFleet), code, dials, false)
}

// answeredFast sends one request and checks that the handler answered it 502 without the
// transport, the dials still at dials.
func (f *failFastHarness) answeredFast(step string, dials int32) *httptest.ResponseRecorder {
	f.t.Helper()
	return f.check(step, getPods(f.h, gkeFleet), http.StatusBadGateway, dials, true)
}

func (f *failFastHarness) check(step string, rec *httptest.ResponseRecorder, code int, dials int32, failedFast bool) *httptest.ResponseRecorder {
	f.t.Helper()
	if rec.Code != code {
		f.t.Fatalf("%s: code = %d, want %d", step, rec.Code, code)
	}
	if got := f.cluster.dials.Load(); got != dials {
		f.t.Fatalf("%s: dials = %d, want %d", step, got, dials)
	}
	ev := lastAuditEvent(f.t, f.sink)
	wantOutcome, wantReason := OutcomeForwarded, ReasonNone
	if code == http.StatusBadGateway {
		wantOutcome = OutcomeUpstreamError
	}
	if failedFast {
		wantReason = ReasonUpstreamFailFast
	}
	if ev.Outcome != wantOutcome || ev.Reason != wantReason {
		f.t.Errorf("%s: outcome, reason = %q, %q; want %q, %q", step, ev.Outcome, ev.Reason, wantOutcome, wantReason)
	}
	if code == http.StatusBadGateway {
		var connectErr *UpstreamConnectError
		if errors.As(ev.Err, &connectErr) == failedFast {
			f.t.Errorf("%s: audit error %T (%v): a connect error is the dial's, never the fail-fast answer's", step, ev.Err, ev.Err)
		}
		if ev.Err == nil || !strings.Contains(ev.Err.Error(), errTestDial.Error()) {
			f.t.Errorf("%s: audit error = %v, want it to carry the dial error", step, ev.Err)
		}
	}
	return rec
}

func (f *failFastHarness) wantFailFastCount(n int) {
	f.t.Helper()
	if want, exposition := failFastCount(n), scrapeMetricsText(f.t, f.metrics); !strings.Contains(exposition, want) {
		f.t.Errorf("metrics lack %q\n%s", want, exposition)
	}
}

// One failed dial starts nothing. After two in a row the cluster's requests get the same
// 502 without a dial, told apart in the audit event and by a counter; another cluster is
// untouched; and once the window is over one request dials again, whose failure alone
// starts the next window.
func TestHandlerFailsFastAfterTwoConnectFailures(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)

	first := f.dialled("first request", http.StatusBadGateway, 1)
	f.dialled("after one failure", http.StatusBadGateway, 2)
	fast := f.answeredFast("after two failures", 2)
	if first.Body.String() != fast.Body.String() {
		t.Errorf("fail-fast body = %s, want the connect failure's %s", fast.Body, first.Body)
	}
	if s := decodeStatus(t, fast); !strings.Contains(s.Message, gkeFleet) || strings.Contains(s.Message, "refused") {
		t.Errorf("message = %q, want the cluster without the dial error", s.Message)
	}
	f.wantFailFastCount(1)
	if want, exposition := `kubeagents_kube_proxy_requests_total{dry_run="false",mode="read-only-dry-run",outcome="upstream_error",resource="pods",status_code="502",subresource="none",verb="list"} 3`+"\n", scrapeMetricsText(t, f.metrics); !strings.Contains(exposition, want) {
		t.Errorf("metrics lack %q\n%s", want, exposition)
	}

	if rec := getPods(f.h, gkeHost); rec.Code != http.StatusOK {
		t.Errorf("another cluster: code = %d, want 200", rec.Code)
	}

	f.advance(testConnectFailureTTL - time.Nanosecond)
	f.answeredFast("at the end of the window", 2)
	f.advance(time.Nanosecond)
	f.dialled("the probe after the window", http.StatusBadGateway, 3)
	f.answeredFast("after the probe failed", 3)
	f.wantFailFastCount(3)
}

// The requests one event fails together count once: the window opens only when a request
// that began after a failure was seen also fails to connect.
func TestHandlerConcurrentConnectFailuresCountOnce(t *testing.T) {
	const together = 5
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	arrived, release := f.cluster.holdAll(t, together)
	codes := make(chan int, together)
	for range together {
		go func() { codes <- getPods(f.h, gkeFleet).Code }()
	}
	for range together {
		<-arrived
	}
	release()
	for range together {
		if code := <-codes; code != http.StatusBadGateway {
			t.Errorf("one of the requests failing together: code = %d, want 502", code)
		}
	}
	if got := f.cluster.dials.Load(); got != together {
		t.Fatalf("dials = %d, want %d", got, together)
	}
	f.dialled("after one event's failures", http.StatusBadGateway, together+1)
	f.answeredFast("after a later failure", together+1)
}

// A probe that has a connection has shown the cluster reachable: the window ends there,
// and the requests that arrive while the probe waits for its answer are forwarded.
func TestHandlerConnectedProbeEndsTheWindow(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	f.dialled("first failure", http.StatusBadGateway, 1)
	f.dialled("second failure", http.StatusBadGateway, 2)
	f.answeredFast("in the window", 2)
	f.cluster.down.Store(false)
	f.advance(testConnectFailureTTL)

	stalled, release := f.cluster.stallNext(t)
	probe := make(chan int, 1)
	go func() { probe <- getPods(f.h, gkeFleet).Code }()
	<-stalled
	f.dialled("while the probe waits for response headers", http.StatusOK, 4)
	release()
	if code := <-probe; code != http.StatusOK {
		t.Errorf("probe: code = %d, want 200", code)
	}
	f.wantFailFastCount(1)
}

// A response between two failed dials starts the count again.
func TestHandlerResponseResetsTheConnectFailureCount(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	f.dialled("first failure", http.StatusBadGateway, 1)
	f.cluster.down.Store(false)
	f.dialled("response", http.StatusOK, 2)
	f.cluster.down.Store(true)
	f.dialled("first failure after the response", http.StatusBadGateway, 3)
	f.dialled("second failure after the response", http.StatusBadGateway, 4)
	f.answeredFast("after two failures in a row", 4)
}

// What the threshold is for: while fresh dials fail, as an upgrade's HTTP/1.1 dial through
// a flaky egress proxy can, a request a pooled connection serves is still forwarded, and
// its response keeps the count from reaching two.
func TestHandlerPooledConnectionOutlivesFailedDials(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	pooled := func(step string, served int32) {
		t.Helper()
		f.check(step, getPodsPooled(f.h, gkeFleet), http.StatusOK, f.cluster.dials.Load(), false)
		if got := f.cluster.served.Load(); got != served {
			t.Fatalf("%s: the cluster served %d requests, want %d", step, got, served)
		}
	}
	if rec := getPodsPooled(f.h, gkeFleet); rec.Code != http.StatusOK || f.cluster.dials.Load() != 1 {
		t.Fatalf("pooling the connection: code = %d after %d dials, want 200 after 1", rec.Code, f.cluster.dials.Load())
	}
	f.cluster.down.Store(true)
	for i := range int32(3) {
		f.dialled("a fresh dial that fails", http.StatusBadGateway, 2+i)
		pooled("over the pooled connection", 2+i)
	}
	f.wantFailFastCount(0)
}

// A dial that fails after the cluster has answered a later request is stale: it began
// before that response, so it does not count towards a window.
func TestHandlerStaleConnectFailureDoesNotCount(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	f.dialled("first failure", http.StatusBadGateway, 1)

	arrived, release := f.cluster.holdNext(t)
	stale := make(chan *httptest.ResponseRecorder, 1)
	go func() { stale <- getPods(f.h, gkeFleet) }()
	<-arrived
	f.cluster.down.Store(false)
	f.dialled("response while the other dial is held", http.StatusOK, 3)
	f.cluster.down.Store(true)
	release()
	if rec := <-stale; rec.Code != http.StatusBadGateway {
		t.Fatalf("the held request: code = %d, want 502", rec.Code)
	}

	f.dialled("first failure after the response", http.StatusBadGateway, 4)
	f.dialled("second failure after the response", http.StatusBadGateway, 5)
	f.answeredFast("after two failures in a row", 5)
}

// A dial that fails while a window is open does not move its end: a cluster that came
// back is refused for one window, however many earlier requests are still failing.
func TestHandlerFailureInAnOpenWindowDoesNotExtendIt(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	arrived, release := f.cluster.holdNext(t)
	early := make(chan *httptest.ResponseRecorder, 1)
	go func() { early <- getPods(f.h, gkeFleet) }()
	<-arrived

	f.dialled("first failure", http.StatusBadGateway, 2)
	f.dialled("second failure", http.StatusBadGateway, 3)
	const half = testConnectFailureTTL / 2
	f.advance(half)
	release()
	if rec := <-early; rec.Code != http.StatusBadGateway {
		t.Fatalf("the held request: code = %d, want 502", rec.Code)
	}
	f.answeredFast("in the window", 3)
	f.advance(testConnectFailureTTL - half)
	f.dialled("the probe, one window after it opened", http.StatusBadGateway, 4)
}

// After the window exactly one of the requests that arrive together dials. The others are
// answered without a dial while that probe gives no sign, for one more window: then a
// second probe is let through, so a probe that waits holds the cluster for a window and
// no longer.
func TestHandlerFailFastAdmitsOneProbePerWindow(t *testing.T) {
	const together = 4
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	f.dialled("first failure", http.StatusBadGateway, 1)
	f.dialled("second failure", http.StatusBadGateway, 2)
	f.advance(testConnectFailureTTL)

	arrived, release := f.cluster.holdNext(t)
	codes := make(chan int, together)
	for range together {
		go func() { codes <- getPods(f.h, gkeFleet).Code }()
	}
	<-arrived
	for range together - 1 {
		if code := <-codes; code != http.StatusBadGateway {
			t.Errorf("beside the probe: code = %d, want 502", code)
		}
	}
	if got := f.cluster.dials.Load(); got != 3 {
		t.Fatalf("dials = %d, want 3: the two failures' and one probe's", got)
	}
	f.wantFailFastCount(together - 1)
	f.advance(testConnectFailureTTL - time.Nanosecond)
	f.answeredFast("the probe silent for less than a window", 3)
	f.advance(time.Nanosecond)
	f.dialled("a second probe, the first silent for a window", http.StatusBadGateway, 4)
	f.answeredFast("after the second probe failed", 4)

	release()
	if code := <-codes; code != http.StatusBadGateway {
		t.Errorf("first probe: code = %d, want 502", code)
	}
	f.answeredFast("after the first probe failed", 4)
	f.advance(testConnectFailureTTL)
	f.dialled("the next probe", http.StatusBadGateway, 5)
}

// A probe that a second probe replaced no longer speaks for the cluster when it fails: its
// late failure does not move the window the second probe's failure opened. Its answer
// still counts, as any sign from the cluster does.
func TestHandlerSupersededProbe(t *testing.T) {
	// replaced leaves the first probe held in its dial and the second one failed, which
	// opened a window at the current time.
	replaced := func(t *testing.T) (f *failFastHarness, first <-chan *httptest.ResponseRecorder, release func()) {
		t.Helper()
		f = newFailFastHarness(t, Config{})
		f.cluster.down.Store(true)
		f.dialled("first failure", http.StatusBadGateway, 1)
		f.dialled("second failure", http.StatusBadGateway, 2)
		f.advance(testConnectFailureTTL)
		arrived, release := f.cluster.holdNext(t)
		held := make(chan *httptest.ResponseRecorder, 1)
		go func() { held <- getPods(f.h, gkeFleet) }()
		<-arrived
		f.advance(testConnectFailureTTL)
		f.dialled("the second probe", http.StatusBadGateway, 4)
		return f, held, release
	}

	t.Run("fails late", func(t *testing.T) {
		f, first, release := replaced(t)
		const half = testConnectFailureTTL / 2
		f.advance(half)
		release()
		if rec := <-first; rec.Code != http.StatusBadGateway {
			t.Fatalf("the first probe: code = %d, want 502", rec.Code)
		}
		f.answeredFast("in the second probe's window", 4)
		f.advance(testConnectFailureTTL - half)
		f.dialled("the probe, one window after the second probe failed", http.StatusBadGateway, 5)
	})
	t.Run("is answered", func(t *testing.T) {
		f, first, release := replaced(t)
		f.answeredFast("in the second probe's window", 4)
		f.cluster.down.Store(false)
		release()
		if rec := <-first; rec.Code != http.StatusOK {
			t.Fatalf("the first probe: code = %d, want 200", rec.Code)
		}
		f.dialled("after the first probe was answered", http.StatusOK, 5)
	})
}

// A probe that ends without a word about the cluster, in an error that is no connection
// failure or in a panic, lets go: the next request is the probe, not refused.
func TestHandlerProbeThatEndsOtherwiseHandsOver(t *testing.T) {
	for name, next := range map[string]func() error{
		"error": func() error { return errors.New("no upstream credential") },
		"panic": func() error { panic("upstream bug") },
	} {
		t.Run(name, func(t *testing.T) {
			f := newFailFastHarness(t, Config{})
			f.cluster.down.Store(true)
			f.dialled("first failure", http.StatusBadGateway, 1)
			f.dialled("second failure", http.StatusBadGateway, 2)
			f.advance(testConnectFailureTTL)

			f.upstream.next.Store(&next)
			func() {
				defer func() { _ = recover() }()
				getPods(f.h, gkeFleet)
			}()
			if f.upstream.next.Load() != nil {
				t.Fatal("the probe was answered without the transport")
			}
			if ev := lastAuditEvent(t, f.sink); ev.Reason != ReasonNone {
				t.Errorf("probe: reason = %q, want none", ev.Reason)
			}
			f.dialled("the request after it", http.StatusBadGateway, 3)
		})
	}
}

// A failed dial the transport does not report as a connect failure, as pkg/upstream's
// upgrades are not, counts for nothing however often it happens.
func TestHandlerUnreportedDialFailuresDoNotCount(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	for want := int32(1); want <= 4; want++ {
		req := httptest.NewRequest(http.MethodGet, "/clusters/"+gkeFleet+"/api/v1/pods", nil)
		req.Header.Set(testUnmarkedHeader, "1")
		if rec := serve(f.h, req); rec.Code != http.StatusBadGateway || f.cluster.dials.Load() != want {
			t.Fatalf("code = %d after %d dials, want 502 after %d", rec.Code, f.cluster.dials.Load(), want)
		}
	}
	if got := f.failures.tracked.Load(); got != 0 {
		t.Errorf("tracked %d clusters, want none", got)
	}
	f.wantFailFastCount(0)
}

// A counted failure lasts connectFailureMemory: one from longer ago adds nothing to a
// failure now, and once nothing has failed for that long nothing is tracked at all.
func TestHandlerForgetsAnOldConnectFailure(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	f.cluster.down.Store(true)
	f.dialled("first failure", http.StatusBadGateway, 1)
	f.advance(connectFailureMemory)
	f.dialled("a failure a minute later", http.StatusBadGateway, 2)
	f.dialled("the failure after it", http.StatusBadGateway, 3)
	f.answeredFast("after two failures within a minute", 3)

	f.cluster.down.Store(false)
	f.advance(testConnectFailureTTL)
	f.dialled("the probe", http.StatusOK, 4)
	f.advance(connectFailureMemory)
	f.dialled("a minute after the cluster answered", http.StatusOK, 5)
	if got := f.failures.tracked.Load(); got != 0 {
		t.Errorf("tracked %d clusters a minute after the last failure, want none", got)
	}
}

// When a pooled connection is dead and the dial that replaces it fails, net/http asks for
// a connection twice for the one request, or once if it had already dropped the dead one.
// Either way the last word is a failed dial, and the request counts as a connect failure.
func TestHandlerDeadPooledConnectionThenFailedDialCounts(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	if rec := getPodsPooled(f.h, gkeFleet); rec.Code != http.StatusOK || f.cluster.dials.Load() != 1 {
		t.Fatalf("pooling the connection: code = %d after %d dials, want 200 after 1", rec.Code, f.cluster.dials.Load())
	}
	f.cluster.server.CloseClientConnections()
	f.cluster.down.Store(true)
	f.check("over the dead connection", getPodsPooled(f.h, gkeFleet), http.StatusBadGateway, 2, false)
	f.check("the failure after it", getPodsPooled(f.h, gkeFleet), http.StatusBadGateway, 3, false)
	f.answeredFast("after two failures", 3)
}

// A cluster that answers is reachable, whatever it answers: no status from the API server
// counts as a failure, and the one the probe gets ends the window.
func TestHandlerUpstreamResponsesDoNotStartFailFast(t *testing.T) {
	for _, status := range []int{
		http.StatusOK, http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound,
		http.StatusInternalServerError, http.StatusServiceUnavailable,
	} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			f := newFailFastHarness(t, Config{})
			f.cluster.status.Store(int32(status))
			relayed := func(step string, dials int32) {
				t.Helper()
				// A 502 here would be the handler's: the statuses above are the cluster's.
				rec := getPods(f.h, gkeFleet)
				if rec.Code != status || f.cluster.dials.Load() != dials || f.cluster.served.Load() != dials-2 {
					t.Fatalf("%s: code = %d after %d dials and %d requests served, want %d after %d and %d",
						step, rec.Code, f.cluster.dials.Load(), f.cluster.served.Load(), status, dials, dials-2)
				}
				if ev := lastAuditEvent(t, f.sink); ev.Outcome != OutcomeForwarded || ev.Reason != ReasonNone {
					t.Errorf("%s: outcome, reason = %q, %q; want forwarded with no reason", step, ev.Outcome, ev.Reason)
				}
			}
			f.cluster.down.Store(true)
			f.dialled("first failure", http.StatusBadGateway, 1)
			f.dialled("second failure", http.StatusBadGateway, 2)
			f.cluster.down.Store(false)
			f.advance(testConnectFailureTTL)
			for i := range int32(4) {
				relayed("response", 3+i)
			}
			f.wantFailFastCount(0)
		})
	}
}

// A caller that leaves while its request is dialling says nothing about the cluster: it
// does not count, and a probe that ends that way hands the probe to the next request.
func TestHandlerCanceledRequestDoesNotCount(t *testing.T) {
	f := newFailFastHarness(t, Config{})
	// leaveWhileDialling sends a request, waits for its dial and cancels it there.
	leaveWhileDialling := func(step string) {
		t.Helper()
		arrived, release := f.cluster.holdNext(t)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan struct{})
		go func() {
			defer close(done)
			serve(f.h, httptest.NewRequest(http.MethodGet, "/clusters/"+gkeFleet+"/api/v1/pods", nil).WithContext(ctx))
		}()
		<-arrived
		cancel()
		<-done
		release()
		if ev := lastAuditEvent(t, f.sink); ev.Outcome != OutcomeCanceled || ev.Reason != ReasonNone {
			t.Errorf("%s: outcome, reason = %q, %q; want canceled with no reason", step, ev.Outcome, ev.Reason)
		}
	}

	f.cluster.down.Store(true)
	leaveWhileDialling("first request")
	f.dialled("first failure", http.StatusBadGateway, 2)
	f.dialled("second failure", http.StatusBadGateway, 3)
	f.answeredFast("after two failures", 3)

	f.advance(testConnectFailureTTL)
	leaveWhileDialling("probe")
	if got := f.cluster.dials.Load(); got != 4 {
		t.Fatalf("dials = %d, want 4: the canceled probe dialled", got)
	}
	f.cluster.down.Store(false)
	f.dialled("the probe after the canceled one", http.StatusOK, 5)
	f.dialled("after the cluster answered", http.StatusOK, 6)
}

// One partition's failed connections never answer another partition's request.
func TestHandlerFailFastIsPerPartition(t *testing.T) {
	f := newFailFastHarness(t, Config{Authenticator: tenantAuthenticator{}, CallerPartition: partitionByTenant})
	f.cluster.down.Store(true)
	for _, step := range []struct {
		tenant string
		dials  int32
	}{{"a", 1}, {"a", 2}, {"a", 2}, {"b", 3}, {"b", 4}, {"b", 4}, {"a", 4}} {
		req := httptest.NewRequest(http.MethodGet, "/clusters/"+gkeFleet+"/api/v1/pods", nil)
		req.Header.Set(testTenantHeader, step.tenant)
		if rec := serve(f.h, req); rec.Code != http.StatusBadGateway || f.cluster.dials.Load() != step.dials {
			t.Fatalf("tenant %s: code = %d after %d dials, want 502 after %d", step.tenant, rec.Code, f.cluster.dials.Load(), step.dials)
		}
	}
}

// Requests that share one fetch share its one connection failure: it counts once, however
// many callers it answered.
func TestHandlerCoalescedConnectFailureCountsOnce(t *testing.T) {
	const callers = 3
	f := newFailFastHarness(t, Config{Cache: &CacheConfig{}})
	f.cluster.down.Store(true)
	arrived, release := f.cluster.holdNext(t)
	codes := make(chan int, callers)
	for range callers {
		go func() { codes <- getPods(f.h, gkeFleet).Code }()
	}
	<-arrived
	waitForFlightWaiters(t, f.h, callers, release)
	release()
	for range callers {
		if code := <-codes; code != http.StatusBadGateway {
			t.Errorf("coalesced caller: code = %d, want 502", code)
		}
	}
	if got := f.cluster.dials.Load(); got != 1 {
		t.Fatalf("dials = %d, want 1: the callers shared a fetch", got)
	}
	f.dialled("after one shared failure", http.StatusBadGateway, 2)
	f.answeredFast("after two failures", 2)
}

// The zero Config.ConnectFailureTTL, and a negative one, leave the handler as it was: there
// is no tracker, every request dials, and the response and the audited error are exactly
// what an upstream that fails with the dial's error always got.
func TestHandlerConnectFailureTTLOffByDefault(t *testing.T) {
	before, _ := newTestHandler(t, Config{Upstream: &recordingTransport{err: errTestDial}})
	wantBody := getPods(before, gkeFleet).Body.String()
	// The body is a Status object, so the message is compared decoded: its quotes are escaped in the JSON.
	var status struct {
		Message string `json:"message"`
	}
	if err := json.Unmarshal([]byte(wantBody), &status); err != nil || status.Message != fmt.Sprintf(upstreamFailed, gkeFleet) {
		t.Fatalf("an upstream error's body = %s (decode error %v), want it to carry the fixed message", wantBody, err)
	}
	for name, ttl := range map[string]time.Duration{"zero": 0, "negative": -time.Second} {
		t.Run(name, func(t *testing.T) {
			u := newDialingUpstream(t, gkeFleet)
			dead := u.clusters[gkeFleet]
			dead.down.Store(true)
			sink, metrics := &recordingSink{}, NewMetrics()
			h, _ := newTestHandler(t, Config{Upstream: u, Audit: sink, Metrics: metrics, ConnectFailureTTL: ttl})
			if tracker := h.(*handler).connectFailures; tracker != nil {
				t.Fatalf("the handler has a connect-failure tracker with ConnectFailureTTL %v", ttl)
			}
			for want := int32(1); want <= 4; want++ {
				rec := getPods(h, gkeFleet)
				if rec.Code != http.StatusBadGateway || dead.dials.Load() != want {
					t.Fatalf("code = %d after %d dials, want 502 after %d", rec.Code, dead.dials.Load(), want)
				}
				if got := rec.Body.String(); got != wantBody {
					t.Errorf("body = %s, want %s", got, wantBody)
				}
				ev := lastAuditEvent(t, sink)
				if ev.Outcome != OutcomeUpstreamError || ev.Reason != ReasonNone {
					t.Errorf("outcome, reason = %q, %q; want an upstream error with no reason", ev.Outcome, ev.Reason)
				}
				// The dial's error itself, not wrapped: no trace is installed to mark it.
				var connectErr *UpstreamConnectError
				if errors.As(ev.Err, &connectErr) || ev.Err == nil || ev.Err.Error() != errTestDial.Error() {
					t.Errorf("audit error = %T (%v), want the dial's own %q", ev.Err, ev.Err, errTestDial)
				}
			}
			if want, exposition := failFastCount(0), scrapeMetricsText(t, metrics); !strings.Contains(exposition, want) {
				t.Errorf("metrics lack %q\n%s", want, exposition)
			}
		})
	}
}

// At maxConnectStates a new cluster is not tracked, so it is never answered for, and no
// tracked one loses its window to make room; a window nothing has asked about for
// connectFailureMemory is forgotten, and the map empties.
func TestConnectFailuresTracksAtMostTheCap(t *testing.T) {
	c := newConnectFailures(testConnectFailureTTL)
	advance := useConnectFailuresClock(c)
	connectErr := &UpstreamConnectError{Err: errTestDial}
	// failed admits one request for key and fails its connection; it reports whether the
	// request was answered without the transport instead.
	failed := func(key upstreamKey) (answeredFast bool) {
		attempt, last := c.admit(key)
		if last != nil {
			return true
		}
		c.observe(key, attempt, connectErr)
		return false
	}
	tracked := func(i int) upstreamKey { return upstreamKey{clusterID: fmt.Sprintf("cluster-%d", i)} }
	for i := range maxConnectStates {
		if failed(tracked(i)) || failed(tracked(i)) || !failed(tracked(i)) {
			t.Fatalf("cluster %d: want two dialled failures, then an answer without a dial", i)
		}
	}
	untracked := upstreamKey{clusterID: "one-too-many"}
	for range 2 * connectFailuresBeforeFailFast {
		if failed(untracked) {
			t.Fatal("a cluster past the cap was answered for")
		}
	}
	if got := len(c.states); got != maxConnectStates || c.tracked.Load() != maxConnectStates {
		t.Errorf("tracked %d clusters (count %d), want %d", got, c.tracked.Load(), maxConnectStates)
	}
	for _, i := range []int{0, maxConnectStates - 1} {
		if !failed(tracked(i)) {
			t.Errorf("cluster %d lost its window to a cluster past the cap", i)
		}
	}

	advance(testConnectFailureTTL + connectFailureMemory)
	if failed(untracked) || failed(untracked) || !failed(untracked) {
		t.Error("with every window long over, a new cluster was not tracked")
	}
	if got := len(c.states); got != 1 || c.tracked.Load() != 1 {
		t.Errorf("tracked %d clusters (count %d) after the old ones were forgotten, want 1", got, c.tracked.Load())
	}
}

// admit, the hooks and observe from many requests at once, on one key and on many: run
// under the race detector, this has no assertion but the state it must end in, where a
// sign from the cluster leaves every key admitted and the count of tracked keys true.
func TestConnectFailuresConcurrentUse(t *testing.T) {
	const (
		workers    = 8
		iterations = 2000
	)
	for name, keys := range map[string]int{"one key": 1, "many keys": 64} {
		t.Run(name, func(t *testing.T) {
			c := newConnectFailures(time.Nanosecond)
			connectErr := &UpstreamConnectError{Err: errTestDial}
			key := func(i int) upstreamKey { return upstreamKey{clusterID: fmt.Sprintf("cluster-%d", i%keys)} }
			var wg sync.WaitGroup
			for w := range workers {
				wg.Add(1)
				go func() {
					defer wg.Done()
					for i := range iterations {
						k := key(w + i)
						attempt, last := c.admit(k)
						if last != nil {
							continue
						}
						hooks := c.watch(context.Background(), k, attempt).Value(connHooksKey{}).(*connHooks)
						hooks.wanted()
						switch (w + i) % 5 {
						case 0, 1:
							c.observe(k, attempt, connectErr)
						case 2:
							hooks.established()
							c.observe(k, attempt, nil)
						case 3:
							c.observe(k, attempt, context.Canceled)
						default:
							c.observe(k, attempt, errRoundTripUnfinished)
						}
					}
				}()
			}
			wg.Wait()
			for i := range keys {
				c.sawReachable(key(i))
				if _, last := c.admit(key(i)); last != nil {
					t.Errorf("%v is refused after a sign from its cluster: %v", key(i), last)
				}
			}
			c.mu.RLock()
			defer c.mu.RUnlock()
			if got, want := c.tracked.Load(), int64(len(c.states)); got != want {
				t.Errorf("tracked = %d, want the %d states held", got, want)
			}
		})
	}
}
