// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package clusterprofiles

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"golang.org/x/oauth2"
	container "google.golang.org/api/container/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
)

// fakeBroker stands in for the credential proxy: it records every request's
// method, path and Authorization header, and answers the GKE describe route
// with a Cluster and everything else with an empty EventList.
type fakeBroker struct {
	mu        sync.Mutex
	requests  []string // "METHOD path"
	auths     []string
	autopilot map[string]bool // cluster name -> Autopilot.Enabled
	// unreachable names clusters whose describe carries no usable endpoint:
	// no external DNS endpoint, and an IP endpoint with no CA.
	unreachable map[string]bool
	// answers overrides the describe of one cluster with a status and body,
	// to tell the broker's own errors from a relayed Google one.
	answers map[string]fakeAnswer
	status  int // non-zero answers every request with it
}

type fakeAnswer struct {
	status int
	body   string
}

// The two shapes an error can arrive in through the broker: one it wrote
// about itself, and Google's, relayed with Google's status.
func brokerError(code string) string { return `{"error":"broker failure","code":"` + code + `"}` }

const googleError503 = `{"error":{"code":503,"message":"backend unavailable","status":"UNAVAILABLE"}}`

func (f *fakeBroker) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	f.requests = append(f.requests, r.Method+" "+r.URL.Path)
	f.auths = append(f.auths, r.Header.Get("Authorization"))
	status := f.status
	f.mu.Unlock()
	if status != 0 {
		// The broker's own error shape, which is not Google's: googleapi
		// then takes the code from the HTTP status, as it does in production.
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(`{"error":"refused","code":"SECURITY_POLICY_BLOCKED"}`))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	const gkePrefix = "/v1/watcher/gcp/container.googleapis.com/v1/projects/"
	if strings.HasPrefix(r.URL.Path, gkePrefix) {
		name := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
		if a, ok := f.answers[name]; ok {
			w.WriteHeader(a.status)
			_, _ = w.Write([]byte(a.body))
			return
		}
		cluster := &container.Cluster{
			Name:      name,
			Endpoint:  "10.0.0.1", // must be ignored in broker mode
			Autopilot: &container.Autopilot{Enabled: f.autopilot[name]},
		}
		if !f.unreachable[name] {
			// Usable addressing, which discovery checks and the broker's
			// config then ignores: the broker resolves the control plane.
			cluster.ControlPlaneEndpointsConfig = &container.ControlPlaneEndpointsConfig{
				DnsEndpointConfig: &container.DNSEndpointConfig{
					AllowExternalTraffic: true,
					Endpoint:             name + ".example.internal",
				},
			}
		}
		_ = json.NewEncoder(w).Encode(cluster)
		return
	}
	_, _ = w.Write([]byte(`{"kind":"EventList","apiVersion":"v1","metadata":{},"items":[]}`))
}

// seen returns copies of the recorded requests and Authorization headers,
// under the lock the handler writes them with.
func (f *fakeBroker) seen() (requests, auths []string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.requests...), append([]string(nil), f.auths...)
}

// newFakeBroker starts a fakeBroker and returns it with a Broker pointed at
// it, whose token file holds "token-1". ADC is made unusable for the test, so
// a broker-mode path that fell back to it would fail rather than quietly reach
// Google with the developer's own credentials.
func newFakeBroker(t *testing.T) (*fakeBroker, *Broker) {
	t.Helper()
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", filepath.Join(t.TempDir(), "no-such-adc.json"))
	fb := &fakeBroker{autopilot: map[string]bool{}, unreachable: map[string]bool{}, answers: map[string]fakeAnswer{}}
	srv := httptest.NewServer(fb)
	t.Cleanup(srv.Close)
	tokenFile := filepath.Join(t.TempDir(), "token")
	writeToken(t, tokenFile, "token-1")
	return fb, &Broker{URL: srv.URL, TokenFile: tokenFile}
}

func writeToken(t *testing.T, path, token string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(token+"\n"), 0o600); err != nil {
		t.Fatalf("write token: %v", err)
	}
}

func TestBrokerFromEnv(t *testing.T) {
	cases := []struct {
		name, url, file string
		want            *Broker
		wantErr         bool
	}{
		{name: "neither set is Workload Identity", want: nil},
		{name: "both set", url: "http://proxy.ns.svc:8765", file: "/var/run/tok",
			want: &Broker{URL: "http://proxy.ns.svc:8765", TokenFile: "/var/run/tok"}},
		{name: "trailing slash is dropped", url: "http://proxy.ns.svc:8765/", file: "/var/run/tok",
			want: &Broker{URL: "http://proxy.ns.svc:8765", TokenFile: "/var/run/tok"}},
		{name: "url alone is an error", url: "http://proxy.ns.svc:8765", wantErr: true},
		{name: "token file alone is an error", file: "/var/run/tok", wantErr: true},
		{name: "not a URL", url: "proxy.ns.svc:8765", file: "/var/run/tok", wantErr: true},
		{name: "wrong scheme", url: "ftp://proxy.ns.svc", file: "/var/run/tok", wantErr: true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(BrokerURLEnv, tc.url)
			t.Setenv(BrokerTokenFileEnv, tc.file)
			got, err := BrokerFromEnv()
			if tc.wantErr {
				if err == nil {
					t.Fatalf("BrokerFromEnv() = %+v, want an error", got)
				}
				return
			}
			if err != nil {
				t.Fatalf("BrokerFromEnv() error: %v", err)
			}
			if (got == nil) != (tc.want == nil) || (got != nil && *got != *tc.want) {
				t.Errorf("BrokerFromEnv() = %+v, want %+v", got, tc.want)
			}
		})
	}
}

// TestDiscoverThroughBroker is the broker mode end to end: the describe goes to
// the proxy's GKE route with the projected token, the config addresses the
// proxy's route for the cluster rather than the endpoint the describe reported,
// the Autopilot bit still travels, and no Google token is minted.
func TestDiscoverThroughBroker(t *testing.T) {
	fb, broker := newFakeBroker(t)
	fb.autopilot["auto"] = true
	dir := t.TempDir()
	writeClusterProfile(t, dir, "cluster-a", "proj", "auto", "us-central1")
	writeClusterProfile(t, dir, "cluster-b", "proj", "std", "europe-west1-b")

	skips := map[string]error{}
	d := Discoverer{
		Broker: broker,
		TokenSource: func(context.Context) (oauth2.TokenSource, error) {
			t.Error("TokenSource called in broker mode")
			return nil, nil
		},
		OnSkip: func(p string, err error) { skips[p] = err },
	}
	clusters, err := d.Discover(context.Background(), dir)
	if err != nil {
		t.Fatalf("Discover: %v", err)
	}
	if len(skips) != 0 || len(clusters) != 2 {
		t.Fatalf("got %d clusters, skips %v; want 2 and none", len(clusters), skips)
	}

	requests, auths := fb.seen()
	wantRequests := []string{
		"GET /v1/watcher/gcp/container.googleapis.com/v1/projects/proj/locations/us-central1/clusters/auto",
		"GET /v1/watcher/gcp/container.googleapis.com/v1/projects/proj/locations/europe-west1-b/clusters/std",
	}
	if strings.Join(requests, "\n") != strings.Join(wantRequests, "\n") {
		t.Errorf("requests:\n%s\nwant:\n%s", strings.Join(requests, "\n"), strings.Join(wantRequests, "\n"))
	}
	for i, a := range auths {
		if a != "Bearer token-1" {
			t.Errorf("request %d Authorization = %q, want the token file's contents", i, a)
		}
	}

	byProfile := map[string]Cluster{}
	for _, c := range clusters {
		byProfile[c.Profile] = c
	}
	for profile, want := range map[string]struct {
		host      string
		autopilot bool
	}{
		"cluster-a": {broker.URL + "/v1/k8s/proj/us-central1/auto", true},
		"cluster-b": {broker.URL + "/v1/k8s/proj/europe-west1-b/std", false},
	} {
		c := byProfile[profile]
		if c.Config.Host != want.host {
			t.Errorf("%s Host = %q, want %q", profile, c.Config.Host, want.host)
		}
		if c.Config.BearerTokenFile != broker.TokenFile || c.Config.BearerToken != "" {
			t.Errorf("%s credential = file %q token %q, want the projected token file only", profile, c.Config.BearerTokenFile, c.Config.BearerToken)
		}
		if len(c.Config.CAData) != 0 || c.Config.WrapTransport != nil {
			t.Errorf("%s carries a CA or a wrapped (Google token) transport in broker mode", profile)
		}
		if c.Autopilot != want.autopilot {
			t.Errorf("%s Autopilot = %v, want %v", profile, c.Autopilot, want.autopilot)
		}
	}
}

// TestDiscoverThroughBrokerSkipsAClusterWithNoUsableEndpoint keeps the skip the
// direct path has: the broker refuses every request for a cluster whose describe
// gives no usable endpoint, so discovery reports it to OnSkip (the discovery
// error counter) rather than returning a cluster whose informer never syncs.
func TestDiscoverThroughBrokerSkipsAClusterWithNoUsableEndpoint(t *testing.T) {
	fb, broker := newFakeBroker(t)
	fb.unreachable["dark"] = true
	dir := t.TempDir()
	writeClusterProfile(t, dir, "cluster-dark", "proj", "dark", "us-central1")
	writeClusterProfile(t, dir, "cluster-ok", "proj", "ok", "us-central1")

	skips := map[string]error{}
	d := Discoverer{Broker: broker, OnSkip: func(p string, err error) { skips[p] = err }}
	clusters, err := d.Discover(context.Background(), dir)
	if err != nil {
		t.Fatalf("Discover: %v", err)
	}
	if len(clusters) != 1 || clusters[0].Profile != "cluster-ok" {
		t.Fatalf("clusters = %v, want only cluster-ok", clusters)
	}
	if skips["cluster-dark"] == nil || len(skips) != 1 {
		t.Fatalf("skips = %v, want cluster-dark alone", skips)
	}
}

// TestDiscoverFailsWhenTheBrokerCannotBeReached keeps a broker that is down
// from reading as every cluster refusing: discovery runs once, so skipping
// them all would leave the fleet unwatched until a restart. It fails instead,
// which the supervisor answers with a restart. An HTTP refusal is still a skip.
func TestDiscoverFailsWhenTheBrokerCannotBeReached(t *testing.T) {
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", filepath.Join(t.TempDir(), "no-such-adc.json"))
	srv := httptest.NewServer(http.NotFoundHandler())
	unreachable := srv.URL
	srv.Close()
	tokenFile := filepath.Join(t.TempDir(), "token")
	writeToken(t, tokenFile, "token-1")
	dir := t.TempDir()
	writeClusterProfile(t, dir, "cluster-a", "proj", "a", "us-central1")

	skips := map[string]error{}
	d := Discoverer{Broker: &Broker{URL: unreachable, TokenFile: tokenFile}, OnSkip: func(p string, err error) { skips[p] = err }}
	clusters, err := d.Discover(context.Background(), dir)
	if err == nil || len(clusters) != 0 {
		t.Fatalf("Discover = %v, %v; want an error and no clusters", clusters, err)
	}
	if !strings.Contains(err.Error(), "credential proxy") || len(skips) != 0 {
		t.Errorf("err = %v, skips = %v; want a credential-proxy error and no skip", err, skips)
	}

	fb, broker := newFakeBroker(t)
	fb.status = http.StatusForbidden
	skips = map[string]error{}
	d = Discoverer{Broker: broker, OnSkip: func(p string, err error) { skips[p] = err }}
	if _, err := d.Discover(context.Background(), dir); err != nil || skips["cluster-a"] == nil {
		t.Errorf("a 403 from the broker: err = %v, skips = %v; want a skip and no error", err, skips)
	}
}

// TestDiscoverSkipsOnlyTheClusterARelayedGoogleErrorNames is the cluster's
// side of the line: GKE answering 503 (or 500, or 404) for one cluster's
// describe is relayed with Google's status and Google's body, and costs that
// profile alone. The other profile is discovered.
func TestDiscoverSkipsOnlyTheClusterARelayedGoogleErrorNames(t *testing.T) {
	for _, answer := range []fakeAnswer{
		{http.StatusServiceUnavailable, googleError503},
		{http.StatusInternalServerError, `{"error":{"code":500,"message":"internal","status":"INTERNAL"}}`},
		{http.StatusUnauthorized, `{"error":{"code":401,"message":"no","status":"UNAUTHENTICATED"}}`},
		{http.StatusForbidden, brokerError("SECURITY_POLICY_BLOCKED")},
	} {
		fb, broker := newFakeBroker(t)
		fb.answers["sick"] = answer
		dir := t.TempDir()
		writeClusterProfile(t, dir, "cluster-sick", "proj", "sick", "us-central1")
		writeClusterProfile(t, dir, "cluster-ok", "proj", "ok", "us-central1")
		skips := map[string]error{}
		d := Discoverer{Broker: broker, OnSkip: func(p string, err error) { skips[p] = err }}
		clusters, err := d.Discover(context.Background(), dir)
		if err != nil || len(clusters) != 1 || clusters[0].Profile != "cluster-ok" || skips["cluster-sick"] == nil {
			t.Errorf("%d %s for one cluster: clusters = %v, err = %v, skips = %v; want cluster-ok discovered and cluster-sick skipped",
				answer.status, answer.body, clusters, err, skips)
		}
	}
}

// TestDiscoverFailsOnAnAnswerTheBrokerWroteAboutItself is the broker's side:
// each code it writes for its own state, and its 401 to this process's token,
// fails discovery even though the other profile would have been fine, because
// every profile in the pass would get the same answer. The supervisor restarts
// the process.
func TestDiscoverFailsOnAnAnswerTheBrokerWroteAboutItself(t *testing.T) {
	answers := []fakeAnswer{{http.StatusUnauthorized, `{"error":"caller could not be authenticated"}`}}
	for code, status := range map[string]int{
		"RELAY_CREDENTIAL_UNAVAILABLE": http.StatusServiceUnavailable,
		"UPSTREAM_UNAVAILABLE":         http.StatusBadGateway,
		"UPSTREAM_TIMEOUT":             http.StatusGatewayTimeout,
		"UPSTREAM_UNRELAYABLE":         http.StatusBadGateway,
		"API_RELAY_DISABLED":           http.StatusServiceUnavailable,
	} {
		answers = append(answers, fakeAnswer{status, brokerError(code)})
	}
	for _, answer := range answers {
		fb, broker := newFakeBroker(t)
		fb.answers["first"] = answer
		dir := t.TempDir()
		writeClusterProfile(t, dir, "cluster-first", "proj", "first", "us-central1")
		writeClusterProfile(t, dir, "cluster-second", "proj", "second", "us-central1")
		skips := map[string]error{}
		d := Discoverer{Broker: broker, OnSkip: func(p string, err error) { skips[p] = err }}
		clusters, err := d.Discover(context.Background(), dir)
		if err == nil || len(clusters) != 0 || len(skips) != 0 {
			t.Errorf("%d %s: clusters = %v, err = %v, skips = %v; want an error, no clusters and no skip",
				answer.status, answer.body, clusters, err, skips)
		}
	}
}

// TestBrokerRereadsTheTokenFile covers the kubelet rotating the projected
// token in place: the next request carries the new one, with no restart.
func TestBrokerRereadsTheTokenFile(t *testing.T) {
	fb, broker := newFakeBroker(t)
	id := Identity{Project: "p", Location: "l", Cluster: "c"}
	if _, err := broker.describeCluster(context.Background(), id); err != nil {
		t.Fatalf("first describe: %v", err)
	}
	writeToken(t, broker.TokenFile, "token-2")
	if _, err := broker.describeCluster(context.Background(), id); err != nil {
		t.Fatalf("second describe: %v", err)
	}
	_, auths := fb.seen()
	if got := strings.Join(auths, ","); got != "Bearer token-1,Bearer token-2" {
		t.Errorf("Authorization headers = %s, want token-1 then token-2", got)
	}

	writeToken(t, broker.TokenFile, "")
	if _, err := broker.describeCluster(context.Background(), id); err == nil {
		t.Error("describe with an empty token file succeeded; want an error rather than an unauthenticated request")
	}
	if requests, _ := fb.seen(); len(requests) != 2 {
		t.Errorf("an empty token file still reached the proxy (%d requests)", len(requests))
	}
}

// TestBrokerClientConfigKeepsThePathPrefix checks client-go keeps Host's path
// as a prefix (rest.DefaultServerURL), so an events list lands on the proxy's
// route for the cluster and not on the proxy's root.
func TestBrokerClientConfigKeepsThePathPrefix(t *testing.T) {
	fb, broker := newFakeBroker(t)
	cfg, err := broker.ClientConfig(Identity{Project: "p", Location: "l", Cluster: "c"})
	if err != nil {
		t.Fatalf("ClientConfig: %v", err)
	}
	client, err := kubernetes.NewForConfig(cfg)
	if err != nil {
		t.Fatalf("NewForConfig: %v", err)
	}
	if _, err := client.CoreV1().Events("").List(context.Background(), metav1.ListOptions{}); err != nil {
		t.Fatalf("list events: %v", err)
	}
	requests, auths := fb.seen()
	if len(requests) != 1 || requests[0] != "GET /v1/k8s/p/l/c/api/v1/events" {
		t.Fatalf("requests = %v, want [GET /v1/k8s/p/l/c/api/v1/events]", requests)
	}
	if auths[0] != "Bearer token-1" {
		t.Errorf("Authorization = %q, want the token file's contents", auths[0])
	}
}

func TestDiscoverThroughBrokerSkips(t *testing.T) {
	cases := []struct {
		name     string
		location string
		status   int
		wantSkip string
		wantReqs int
	}{
		{name: "proxy refuses the describe", location: "us-central1", status: http.StatusForbidden,
			wantSkip: "through the credential proxy", wantReqs: 1},
		{name: "identity that would escape its path segment", location: "us/../../v1/other",
			wantSkip: "cannot be a proxy path segment", wantReqs: 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fb, broker := newFakeBroker(t)
			fb.status = tc.status
			dir := t.TempDir()
			writeClusterProfile(t, dir, "cluster-x", "proj", "x", tc.location)
			skips := map[string]error{}
			d := Discoverer{Broker: broker, OnSkip: func(p string, err error) { skips[p] = err }}
			clusters, err := d.Discover(context.Background(), dir)
			if err != nil {
				t.Fatalf("Discover: %v", err)
			}
			if len(clusters) != 0 {
				t.Errorf("got %d clusters, want the profile skipped", len(clusters))
			}
			if err := skips["cluster-x"]; err == nil || !strings.Contains(err.Error(), tc.wantSkip) {
				t.Errorf("skip = %v, want one mentioning %q", err, tc.wantSkip)
			}
			if strings.Contains(skips["cluster-x"].Error(), "no Google credentials") {
				t.Errorf("broker-mode skip blames Google credentials: %v", skips["cluster-x"])
			}
			if requests, _ := fb.seen(); len(requests) != tc.wantReqs {
				t.Errorf("proxy saw %d requests, want %d: %v", len(requests), tc.wantReqs, requests)
			}
		})
	}
}

// TestABrokerRefusalReachesTheJoinAsAStatusError pins what the drift detector's
// join sees when the broker refuses a kind: the credential proxy answers with a
// metav1.Status (test_a_refusal_is_a_kubernetes_status_naming_the_rule pins the
// same body on the Python side), and client-go's dynamic client, which the join
// reads with, turns it into a Forbidden StatusError carrying the rule id. The
// join forwards the record with that error as its lookup error. The broker's
// earlier body, which was not a Status, reached the join as a bare Forbidden
// with the rule id gone; the second case keeps that difference visible.
func TestABrokerRefusalReachesTheJoinAsAStatusError(t *testing.T) {
	const rule = "kubernetes.watcher.kind"
	for _, tc := range []struct {
		name     string
		body     string
		wantRule bool
	}{
		{
			name: "status body",
			body: `{"kind":"Status","apiVersion":"v1","metadata":{},"status":"Failure",` +
				`"message":"SECURITY_POLICY_BLOCKED (` + rule + `): The watcher's Kubernetes route reads only the kinds in its table; the drift record is reported without ownership.",` +
				`"reason":"Forbidden","details":{"causes":[{"reason":"SECURITY_POLICY_BLOCKED","message":"` + rule + `"}]},"code":403}`,
			wantRule: true,
		},
		{
			name:     "earlier body",
			body:     `{"status":"blocked","code":"SECURITY_POLICY_BLOCKED","rule":"` + rule + `","message":"refused"}`,
			wantRule: false,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusForbidden)
				_, _ = w.Write([]byte(tc.body))
			}))
			t.Cleanup(srv.Close)
			tokenFile := filepath.Join(t.TempDir(), "token")
			writeToken(t, tokenFile, "token-1")
			broker := &Broker{URL: srv.URL, TokenFile: tokenFile}
			cfg, err := broker.ClientConfig(Identity{Project: "p", Location: "l", Cluster: "c"})
			if err != nil {
				t.Fatalf("ClientConfig: %v", err)
			}
			client, err := dynamic.NewForConfig(cfg)
			if err != nil {
				t.Fatalf("dynamic.NewForConfig: %v", err)
			}
			pods := schema.GroupVersionResource{Version: "v1", Resource: "pods"}
			_, err = client.Resource(pods).Namespace("default").Get(context.Background(), "web-0", metav1.GetOptions{})
			if !apierrors.IsForbidden(err) {
				t.Fatalf("Get error = %v, want a Forbidden", err)
			}
			if got := strings.Contains(err.Error(), rule); got != tc.wantRule {
				t.Errorf("rule id in %q = %v, want %v", err.Error(), got, tc.wantRule)
			}
		})
	}
}

// TestDescribeClusterThroughTheBroker covers the exported describe a caller
// that already holds a Broker makes: a Discoverer with a Broker and no Describe
// reaches the broker's GKE route, and the answer's currentNodeCount, which the
// broker's projection keeps, comes back on the Cluster.
func TestDescribeClusterThroughTheBroker(t *testing.T) {
	fb, broker := newFakeBroker(t)
	fb.answers["c"] = fakeAnswer{status: http.StatusOK, body: `{"name":"c","currentNodeCount":7}`}
	d := Discoverer{Broker: broker}
	cluster, err := d.DescribeCluster(context.Background(), Identity{Project: "p", Location: "l", Cluster: "c"})
	if err != nil {
		t.Fatalf("DescribeCluster: %v", err)
	}
	if cluster.CurrentNodeCount != 7 {
		t.Errorf("CurrentNodeCount = %d; want 7", cluster.CurrentNodeCount)
	}
	requests, _ := fb.seen()
	want := "GET /v1/watcher/gcp/container.googleapis.com/v1/projects/p/locations/l/clusters/c"
	if len(requests) != 1 || requests[0] != want {
		t.Errorf("requests = %v; want exactly [%s]", requests, want)
	}
}

// TestDescribeClusterFillsTheBrokerFromTheEnvironment covers the describe the
// shipped watcher makes: its fleet-shape probe binds DescribeCluster on a
// zero-value Discoverer, with neither Describe nor Broker set, so the broker
// has to be filled from BrokerURLEnv and BrokerTokenFileEnv the way
// DiscoverAndBuild fills it. The one GKE request lands on the fake the
// environment names, bearing the token from the file it names; without the
// fill the describe would fall through to the GKE API, which newFakeBroker
// leaves no credential for.
func TestDescribeClusterFillsTheBrokerFromTheEnvironment(t *testing.T) {
	fb, envBroker := newFakeBroker(t)
	fb.answers["c"] = fakeAnswer{status: http.StatusOK, body: `{"name":"c","currentNodeCount":5}`}
	t.Setenv(BrokerURLEnv, envBroker.URL)
	t.Setenv(BrokerTokenFileEnv, envBroker.TokenFile)
	var d Discoverer
	cluster, err := d.DescribeCluster(context.Background(), Identity{Project: "p", Location: "l", Cluster: "c"})
	if err != nil {
		t.Fatalf("DescribeCluster on a zero Discoverer with the broker in the environment: %v", err)
	}
	if cluster.CurrentNodeCount != 5 {
		t.Errorf("CurrentNodeCount = %d; want 5", cluster.CurrentNodeCount)
	}
	requests, auths := fb.seen()
	want := "GET /v1/watcher/gcp/container.googleapis.com/v1/projects/p/locations/l/clusters/c"
	if len(requests) != 1 || requests[0] != want {
		t.Errorf("requests = %v; want exactly [%s]", requests, want)
	}
	if got := strings.Join(auths, ","); got != "Bearer token-1" {
		t.Errorf("Authorization headers = %q; want the token from the file the environment names", got)
	}
	if d.Broker != nil {
		t.Error("DescribeCluster wrote the filled broker back onto the caller's value; the fill is per call")
	}
}

// TestDescribeClusterRefusesHalfABrokerPair: the fill applies BrokerFromEnv's
// rule, so one of the two variables without the other is the describe's error
// rather than a fall back to the GKE API on the pod's own identity.
func TestDescribeClusterRefusesHalfABrokerPair(t *testing.T) {
	fb, envBroker := newFakeBroker(t)
	t.Setenv(BrokerURLEnv, envBroker.URL)
	t.Setenv(BrokerTokenFileEnv, "")
	var d Discoverer
	if _, err := d.DescribeCluster(context.Background(), Identity{Project: "p", Location: "l", Cluster: "c"}); err == nil {
		t.Fatal("DescribeCluster with only the broker URL set succeeded; want BrokerFromEnv's error")
	} else if !strings.Contains(err.Error(), BrokerTokenFileEnv) {
		t.Errorf("error = %v; want it to name %s", err, BrokerTokenFileEnv)
	}
	if requests, _ := fb.seen(); len(requests) != 0 {
		t.Errorf("half a pair still reached the broker: %v", requests)
	}
}

// TestDescribeClusterPrefersTheStub: a Describe field wins over the broker,
// as it does inside Discover, so a test that stubs the describe is not
// reached through by a broker the environment names.
func TestDescribeClusterPrefersTheStub(t *testing.T) {
	fb, broker := newFakeBroker(t)
	d := Discoverer{Broker: broker, Describe: func(_ context.Context, id Identity) (*container.Cluster, error) {
		return &container.Cluster{Name: id.Cluster, CurrentNodeCount: 3}, nil
	}}
	cluster, err := d.DescribeCluster(context.Background(), Identity{Project: "p", Location: "l", Cluster: "c"})
	if err != nil {
		t.Fatalf("DescribeCluster: %v", err)
	}
	if cluster.CurrentNodeCount != 3 {
		t.Errorf("CurrentNodeCount = %d; want the stub's 3", cluster.CurrentNodeCount)
	}
	if requests, _ := fb.seen(); len(requests) != 0 {
		t.Errorf("the stubbed describe reached the broker: %v", requests)
	}
}

func TestBrokerSharedHTTPClientAndServiceIsolation(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	tokA := filepath.Join(dir, "token-a")
	tokB := filepath.Join(dir, "token-b")
	writeToken(t, tokA, "token-a")
	writeToken(t, tokB, "token-b")

	b1 := &Broker{URL: "http://broker-a.internal:8765", TokenFile: tokA}
	b1Copy := &Broker{URL: "http://broker-a.internal:8765", TokenFile: tokA, UniverseDomain: DefaultUniverseDomain}
	bDiffToken := &Broker{URL: "http://broker-a.internal:8765", TokenFile: tokB}
	bDiffURL := &Broker{URL: "http://broker-b.internal:8765", TokenFile: tokA}
	bDiffUniverse := &Broker{URL: "http://broker-a.internal:8765", TokenFile: tokA, UniverseDomain: "universe.example.test"}

	hc1 := b1.HTTPClient()
	hc1Copy := b1Copy.HTTPClient()
	if hc1 == hc1Copy {
		t.Fatal("HTTPClient() returned the same mutable *http.Client pointer; want fresh clients")
	}
	hc1.Timeout = 1
	if hc1Copy.Timeout != 0 {
		t.Fatal("mutating Timeout on one Broker.HTTPClient() affected another")
	}

	svc1, err := sharedBrokerContainerService(ctx, b1)
	if err != nil {
		t.Fatalf("sharedBrokerContainerService(b1): %v", err)
	}
	svc1Copy, err := sharedBrokerContainerService(ctx, b1Copy)
	if err != nil {
		t.Fatalf("sharedBrokerContainerService(b1Copy): %v", err)
	}
	if svc1 != svc1Copy {
		t.Fatalf("equivalent brokers did not share *container.Service: %p vs %p", svc1, svc1Copy)
	}

	for name, other := range map[string]*Broker{
		"TokenFile":      bDiffToken,
		"URL":            bDiffURL,
		"UniverseDomain": bDiffUniverse,
	} {
		otherSvc, err := sharedBrokerContainerService(ctx, other)
		if err != nil {
			t.Fatalf("sharedBrokerContainerService(%s): %v", name, err)
		}
		if otherSvc == svc1 {
			t.Fatalf("broker differing in %s shared *container.Service with baseline", name)
		}
	}

	// Swapping http.DefaultTransport must invalidate the service cache for the
	// new base transport.
	origDefault := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = origDefault })

	replacement := origDefault.(*http.Transport).Clone()
	http.DefaultTransport = replacement

	hcAfterSwap := b1.HTTPClient()
	if tr, ok := hcAfterSwap.Transport.(*bearerFileTransport); !ok || tr.base != replacement {
		t.Fatalf("broker HTTPClient transport base after swap = %T (%v); want replacement *http.Transport", hcAfterSwap.Transport, ok)
	}
	svcAfterSwap, err := sharedBrokerContainerService(ctx, b1)
	if err != nil {
		t.Fatalf("sharedBrokerContainerService after swap: %v", err)
	}
	if svcAfterSwap == svc1 {
		t.Fatal("swapping http.DefaultTransport returned a stale cached *container.Service")
	}

	// Non-*http.Transport DefaultTransport must bypass the cache cleanly and
	// route requests through the replacement RoundTripper.
	_, liveBroker := newFakeBroker(t)
	var called int
	http.DefaultTransport = roundTripperFunc(func(r *http.Request) (*http.Response, error) {
		called++
		return origDefault.RoundTrip(r)
	})
	svcCustom1, err := sharedBrokerContainerService(ctx, liveBroker)
	if err != nil {
		t.Fatalf("sharedBrokerContainerService(custom 1): %v", err)
	}
	svcCustom2, err := sharedBrokerContainerService(ctx, liveBroker)
	if err != nil {
		t.Fatalf("sharedBrokerContainerService(custom 2): %v", err)
	}
	if svcCustom1 == svcCustom2 || svcCustom1 == svc1 || svcCustom1 == svcAfterSwap {
		t.Fatal("non-*http.Transport DefaultTransport returned a cached *container.Service")
	}
	if _, err := liveBroker.describeCluster(ctx, Identity{Project: "p", Location: "us-central1", Cluster: "c"}); err != nil {
		t.Fatalf("describeCluster through custom DefaultTransport: %v", err)
	}
	if called == 0 {
		t.Fatal("describeCluster did not invoke the swapped non-*http.Transport DefaultTransport")
	}
}

func TestBrokerCachesBoundedAndRaceSafe(t *testing.T) {
	ctx := context.Background()

	brokerServicesMu.Lock()
	clear(brokerServices)
	brokerServicesMu.Unlock()

	for i := range maxBrokerCacheEntries + 10 {
		b := &Broker{
			URL:       fmt.Sprintf("http://broker-%d.internal:8765", i),
			TokenFile: fmt.Sprintf("/nonexistent/token-%d", i),
		}
		if _, err := sharedBrokerContainerService(ctx, b); err != nil {
			t.Fatalf("iter %d: %v", i, err)
		}
		brokerServicesMu.RLock()
		nSvc := len(brokerServices)
		brokerServicesMu.RUnlock()
		if nSvc > maxBrokerCacheEntries {
			t.Fatalf("brokerServices len = %d; exceeds cap %d", nSvc, maxBrokerCacheEntries)
		}
	}

	_, broker := newFakeBroker(t)
	var wg sync.WaitGroup
	for g := range 8 {
		wg.Add(1)
		go func(worker int) {
			defer wg.Done()
			for j := range 10 {
				id := Identity{Project: "p", Location: "us-central1", Cluster: fmt.Sprintf("c-%d-%d", worker, j)}
				if _, err := broker.describeCluster(ctx, id); err != nil {
					t.Errorf("describeCluster(%v): %v", id, err)
				}
			}
		}(g)
	}
	wg.Wait()
}

func TestBrokerResolveAPIHostAndWatcherGCPBaseURL(t *testing.T) {
	cases := []struct {
		name     string
		universe string
		apiHost  string
		wantHost string
		wantBase string
	}{
		{
			name:     "default commercial monitoring",
			universe: "",
			apiHost:  MonitoringAPIHost,
			wantHost: "monitoring.googleapis.com",
			wantBase: "http://proxy.ns.svc:8765/v1/watcher/gcp/monitoring.googleapis.com/",
		},
		{
			name:     "explicit googleapis.com monitoring",
			universe: DefaultUniverseDomain,
			apiHost:  MonitoringAPIHost,
			wantHost: "monitoring.googleapis.com",
			wantBase: "http://proxy.ns.svc:8765/v1/watcher/gcp/monitoring.googleapis.com/",
		},
		{
			name:     "custom universe monitoring",
			universe: "custom-universe.example",
			apiHost:  MonitoringAPIHost,
			wantHost: "monitoring.custom-universe.example",
			wantBase: "http://proxy.ns.svc:8765/v1/watcher/gcp/monitoring.custom-universe.example/",
		},
		{
			name:     "custom universe container",
			universe: "CUSTOM-UNIVERSE.EXAMPLE",
			apiHost:  ContainerAPIHost,
			wantHost: "container.custom-universe.example",
			wantBase: "http://proxy.ns.svc:8765/v1/watcher/gcp/container.custom-universe.example/",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			b := &Broker{URL: "http://proxy.ns.svc:8765", TokenFile: "/var/run/tok", UniverseDomain: tc.universe}
			if got := b.ResolveAPIHost(tc.apiHost); got != tc.wantHost {
				t.Errorf("ResolveAPIHost(%q) = %q, want %q", tc.apiHost, got, tc.wantHost)
			}
			if got := b.WatcherGCPBaseURL(tc.apiHost); got != tc.wantBase {
				t.Errorf("WatcherGCPBaseURL(%q) = %q, want %q", tc.apiHost, got, tc.wantBase)
			}
		})
	}
}
