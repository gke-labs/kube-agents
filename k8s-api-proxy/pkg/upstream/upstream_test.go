package upstream

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/oauth2"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	testClusterID = "gke_proj_us-central1_c1"
	testToken     = "google-token"
	testSAToken   = "in-cluster-token"
)

// fakeAPIServer is a TLS API server that, like kube-apiserver, offers HTTP/2, and records each
// request's Authorization header, URL and protocol.
type fakeAPIServer struct {
	*httptest.Server
	mu     sync.Mutex
	seen   []string
	protos []string
}

func newFakeAPIServer(t *testing.T, handler http.HandlerFunc) *fakeAPIServer {
	t.Helper()
	s := &fakeAPIServer{}
	s.Server = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		s.seen = append(s.seen, r.Header.Get("Authorization")+" "+r.URL.RequestURI())
		s.protos = append(s.protos, r.Proto)
		s.mu.Unlock()
		if handler != nil {
			handler(w, r)
			return
		}
		_, _ = io.WriteString(w, "ok")
	}))
	s.EnableHTTP2 = true
	s.StartTLS()
	t.Cleanup(s.Close)
	return s
}

func (s *fakeAPIServer) caPEM() []byte {
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: s.Certificate().Raw})
}

// selfSignedCAPEM returns a CA certificate that signed none of the test servers' certificates.
// Every httptest TLS server shares one certificate, so another server's would not do.
func selfSignedCAPEM(t *testing.T) []byte {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "other-ca"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		KeyUsage:              x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
}

func (s *fakeAPIServer) requests() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.seen...)
}

// fakeContainerAPI describes every cluster as desc returns it and counts the calls.
type fakeContainerAPI struct {
	*httptest.Server
	calls atomic.Int32
}

func newFakeContainerAPI(t *testing.T, status int, desc func() clusterDescription) *fakeContainerAPI {
	t.Helper()
	f := &fakeContainerAPI{}
	f.Server = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer "+testToken {
			http.Error(w, "unauthenticated", http.StatusUnauthorized)
			return
		}
		if r.URL.Path != "/v1/projects/proj/locations/us-central1/clusters/c1" {
			http.NotFound(w, r)
			return
		}
		if status != http.StatusOK {
			http.Error(w, "failed", status)
			return
		}
		_ = json.NewEncoder(w).Encode(desc())
	}))
	t.Cleanup(f.Close)
	return f
}

func ipEndpoint(s *fakeAPIServer) func() clusterDescription {
	return func() clusterDescription {
		var d clusterDescription
		d.Endpoint = strings.TrimPrefix(s.URL, "https://")
		d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(s.caPEM())
		return d
	}
}

func newTestTransport(t *testing.T, inCluster, gke *fakeAPIServer, api *fakeContainerAPI, mutate func(*Config)) *Transport {
	t.Helper()
	cfg := Config{
		InCluster: &rest.Config{
			Host:            inCluster.URL,
			BearerToken:     testSAToken,
			TLSClientConfig: rest.TLSClientConfig{CAData: inCluster.caPEM()},
		},
		TokenSource:     oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
		ContainerAPIURL: api.URL,
	}
	if mutate != nil {
		mutate(&cfg)
	}
	tr, err := New(context.Background(), cfg)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	if gke != nil {
		tr.dnsCAData = gke.caPEM()
	}
	tr.discovery.Transport.(*oauth2.Transport).Base = api.Client().Transport
	return tr
}

// fakeClock is a settable Transport.now.
type fakeClock struct {
	mu sync.Mutex
	t  time.Time
}

func useFakeClock(tr *Transport) *fakeClock {
	c := &fakeClock{t: time.Now()}
	tr.now = func() time.Time {
		c.mu.Lock()
		defer c.mu.Unlock()
		return c.t
	}
	return c
}

func (c *fakeClock) advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

func roundTrip(t *testing.T, tr *Transport, clusterID, path string) (*http.Response, error) {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, path, nil)
	req.RequestURI = ""
	req.URL.Scheme, req.URL.Host, req.Host = "", "", ""
	resp, err := tr.RoundTripCluster(context.Background(), clusterID, req)
	if err == nil {
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
	}
	return resp, err
}

func TestRoundTripGKEClusterByIPEndpoint(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
	tr := newTestTransport(t, inCluster, nil, api, nil)

	for range 2 {
		resp, err := roundTrip(t, tr, testClusterID, "/api/v1/namespaces/default/pods?limit=5")
		if err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("RoundTripCluster = %v, %v", resp, err)
		}
	}
	want := "Bearer " + testToken + " /api/v1/namespaces/default/pods?limit=5"
	if got := gke.requests(); len(got) != 2 || got[0] != want || got[1] != want {
		t.Errorf("GKE API server saw %q, want %q twice", got, want)
	}
	if n := api.calls.Load(); n != 1 {
		t.Errorf("Container API calls = %d, want 1: the endpoint is cached", n)
	}
	if got := inCluster.requests(); len(got) != 0 {
		t.Errorf("in-cluster API server saw %q, want nothing", got)
	}
}

func TestRoundTripGKEClusterByDNSEndpoint(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	yes := true
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		var d clusterDescription
		// The IP endpoint is unreachable and has no CA; rule 1 must not use it.
		d.Endpoint = "192.0.2.1"
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = strings.TrimPrefix(gke.URL, "https://")
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
		return d
	})
	tr := newTestTransport(t, inCluster, gke, api, nil)

	if resp, err := roundTrip(t, tr, testClusterID, "/version"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster = %v, %v", resp, err)
	}
	if got := gke.requests(); len(got) != 1 || got[0] != "Bearer "+testToken+" /version" {
		t.Errorf("GKE API server saw %q", got)
	}
}

func TestRoundTripInCluster(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, nil)
	tr := newTestTransport(t, inCluster, nil, api, func(c *Config) { c.HostClusterID = testClusterID })

	for _, id := range []string{k8sapiproxy.InClusterID, testClusterID} {
		if resp, err := roundTrip(t, tr, id, "/api"); err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("RoundTripCluster(%q) = %v, %v", id, resp, err)
		}
	}
	want := "Bearer " + testSAToken + " /api"
	if got := inCluster.requests(); len(got) != 2 || got[0] != want || got[1] != want {
		t.Errorf("in-cluster API server saw %q, want %q twice", got, want)
	}
	if n := api.calls.Load(); n != 0 {
		t.Errorf("Container API calls = %d, want 0", n)
	}
}

func TestRoundTripRefusesKindCluster(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, nil)
	tr := newTestTransport(t, inCluster, nil, api, nil)

	if _, err := roundTrip(t, tr, "kind-dev", "/api"); err == nil {
		t.Fatal("RoundTripCluster(kind-dev) succeeded")
	}
	if got := inCluster.requests(); len(got) != 0 {
		t.Errorf("in-cluster API server saw %q: a kind cluster must not fall back to it", got)
	}
}

func TestRoundTripCachesDiscoveryFailure(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusForbidden, nil)
	tr := newTestTransport(t, inCluster, nil, api, nil)

	for range 3 {
		if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
			t.Fatal("RoundTripCluster succeeded with a failing Container API")
		}
	}
	if n := api.calls.Load(); n != 1 {
		t.Errorf("Container API calls = %d, want 1: the failure is cached", n)
	}
}

func TestRoundTripSharesConcurrentDiscovery(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	release := make(chan struct{})
	describe := ipEndpoint(gke)
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		<-release
		return describe()
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)

	const callers = 8
	var wg sync.WaitGroup
	errs := make(chan error, callers)
	for range callers {
		wg.Go(func() {
			if _, err := roundTrip(t, tr, testClusterID, "/api"); err != nil {
				errs <- err
			}
		})
	}
	time.Sleep(100 * time.Millisecond)
	close(release)
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Errorf("RoundTripCluster: %v", err)
	}
	if n := api.calls.Load(); n != 1 {
		t.Errorf("Container API calls = %d, want 1", n)
	}
}

func TestRoundTripRediscoversAfterTransportError(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
	tr := newTestTransport(t, inCluster, nil, api, nil)
	clock := useFakeClock(tr)

	if _, err := roundTrip(t, tr, testClusterID, "/api"); err != nil {
		t.Fatalf("RoundTripCluster: %v", err)
	}
	gke.Close()
	for range 3 {
		if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
			t.Fatal("RoundTripCluster succeeded against a closed API server")
		}
	}
	if n := api.calls.Load(); n != 1 {
		t.Errorf("Container API calls = %d, want 1: a failing endpoint is not described again within the failure TTL", n)
	}
	clock.advance(failureTTL)
	if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
		t.Fatal("RoundTripCluster succeeded against a closed API server")
	}
	if n := api.calls.Load(); n != 2 {
		t.Errorf("Container API calls = %d, want 2: a transport error shortens the cached endpoint to the failure TTL", n)
	}
}

func TestRoundTripCacheExpiry(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		ttl    time.Duration
	}{
		{"endpoint", http.StatusOK, defaultEndpointTTL},
		{"failure", http.StatusForbidden, failureTTL},
	} {
		t.Run(tc.name, func(t *testing.T) {
			inCluster := newFakeAPIServer(t, nil)
			gke := newFakeAPIServer(t, nil)
			api := newFakeContainerAPI(t, tc.status, ipEndpoint(gke))
			tr := newTestTransport(t, inCluster, nil, api, nil)
			clock := useFakeClock(tr)

			_, _ = roundTrip(t, tr, testClusterID, "/api")
			clock.advance(tc.ttl - time.Second)
			_, _ = roundTrip(t, tr, testClusterID, "/api")
			if n := api.calls.Load(); n != 1 {
				t.Errorf("Container API calls before the TTL = %d, want 1", n)
			}
			clock.advance(time.Second)
			_, _ = roundTrip(t, tr, testClusterID, "/api")
			if n := api.calls.Load(); n != 2 {
				t.Errorf("Container API calls after the TTL = %d, want 2", n)
			}
		})
	}
}

func TestRoundTripCachesSlowDiscoveryFailure(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	var clock *fakeClock
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		// The describe outlasts failureTTL, then returns a cluster with no endpoint.
		clock.advance(2 * failureTTL)
		return clusterDescription{}
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)
	clock = useFakeClock(tr)

	for range 2 {
		if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
			t.Fatal("RoundTripCluster succeeded for a cluster with no endpoint")
		}
	}
	if n := api.calls.Load(); n != 1 {
		t.Errorf("Container API calls = %d, want 1: the failure TTL runs from when the describe ended", n)
	}
}

func TestRoundTripPrunesExpiredEntries(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, nil)
	tr := newTestTransport(t, inCluster, nil, api, nil)
	clock := useFakeClock(tr)

	for _, id := range []string{"gke_proj_us-central1_a", "gke_proj_us-central1_b"} {
		_, _ = roundTrip(t, tr, id, "/api")
	}
	clock.advance(failureTTL)
	_, _ = roundTrip(t, tr, "gke_proj_us-central1_c", "/api")
	tr.mu.Lock()
	defer tr.mu.Unlock()
	if len(tr.clusters) != 1 {
		t.Errorf("cached clusters = %d, want 1: expired entries are dropped", len(tr.clusters))
	}
}

func TestRoundTripCancelledCallerDoesNotFailOthers(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	started, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	describe := ipEndpoint(gke)
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		once.Do(func() { close(started) })
		// Giving up with the test lets the server's Close return if an assertion below fails
		// before release is closed.
		select {
		case <-release:
		case <-t.Context().Done():
		}
		return describe()
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)

	ctx, cancel := context.WithCancel(context.Background())
	first := make(chan error, 1)
	go func() {
		req := httptest.NewRequest(http.MethodGet, "/api", nil)
		req.RequestURI = ""
		_, err := tr.RoundTripCluster(ctx, testClusterID, req)
		first <- err
	}()
	select {
	case <-started:
	case err := <-first:
		t.Fatalf("RoundTripCluster returned before the describe started: %v", err)
	}
	cancel()
	if err := <-first; err == nil {
		t.Fatal("the cancelled caller succeeded")
	}
	close(release)
	if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster after another caller gave up = %v, %v", resp, err)
	}
	if n := api.calls.Load(); n != 1 {
		t.Errorf("Container API calls = %d, want 1: the shared resolution completed", n)
	}
}

func TestRoundTripPassesNotModified(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNotModified)
	})
	api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
	tr := newTestTransport(t, inCluster, nil, api, nil)

	if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusNotModified {
		t.Fatalf("RoundTripCluster = %v, %v; want a 304", resp, err)
	}
}

func TestRoundTripDropsCallerAuthorization(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, nil)
	tr := newTestTransport(t, inCluster, nil, api, nil)

	req := httptest.NewRequest(http.MethodGet, "/api", nil)
	req.RequestURI = ""
	req.Header.Set("Authorization", "Bearer caller-token")
	resp, err := tr.RoundTripCluster(context.Background(), k8sapiproxy.InClusterID, req)
	if err != nil {
		t.Fatalf("RoundTripCluster: %v", err)
	}
	_ = resp.Body.Close()
	if got := inCluster.requests(); len(got) != 1 || got[0] != "Bearer "+testSAToken+" /api" {
		t.Errorf("in-cluster API server saw %q, want the service account token", got)
	}
}

func TestRoundTripEmptyClusterIDIsNotInCluster(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, nil)
	tr := newTestTransport(t, inCluster, nil, api, nil)

	if _, err := roundTrip(t, tr, "", "/api"); err == nil {
		t.Fatal("RoundTripCluster accepted an empty cluster ID")
	}
	if got := inCluster.requests(); len(got) != 0 {
		t.Errorf("in-cluster API server saw %q", got)
	}
}

func TestNewRejectsConfig(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	base := Config{
		InCluster:   &rest.Config{Host: inCluster.URL},
		TokenSource: oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
	}
	for name, mutate := range map[string]func(*Config){
		"invalid host cluster ID":    func(c *Config) { c.HostClusterID = "kind-dev" },
		"plain HTTP container API":   func(c *Config) { c.ContainerAPIURL = "http://container.example" },
		"plain HTTP in-cluster host": func(c *Config) { c.InCluster = &rest.Config{Host: "http://10.0.0.1"} },
	} {
		cfg := base
		mutate(&cfg)
		if _, err := New(context.Background(), cfg); err == nil {
			t.Errorf("%s: New succeeded", name)
		}
	}
}

func TestTargetURL(t *testing.T) {
	for _, tc := range []struct {
		in, want string
	}{
		{"1.2.3.4", "https://1.2.3.4"},
		{"2001:db8::1", "https://[2001:db8::1]"},
		{"gke-x.goog:443", "https://gke-x.goog:443"},
		{"https://gke-x.goog", "https://gke-x.goog"},
		{"http://gke-x.goog", ""},
		{"https://gke-x.goog/path", ""},
		{"https://user@gke-x.goog", ""},
	} {
		got, err := targetURL(tc.in)
		if tc.want == "" {
			if err == nil {
				t.Errorf("targetURL(%q) = %v, want an error", tc.in, got)
			}
			continue
		}
		if err != nil || got.String() != tc.want {
			t.Errorf("targetURL(%q) = %v, %v; want %s", tc.in, got, err, tc.want)
		}
	}
}

func TestRoundTripRefusesRedirect(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "https://elsewhere.example/api", http.StatusFound)
	})
	api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
	tr := newTestTransport(t, inCluster, nil, api, nil)

	if resp, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
		t.Fatalf("RoundTripCluster relayed a %d", resp.StatusCode)
	}
}

func TestRoundTripRefusesPlainHTTPEndpoint(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	yes := true
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		var d clusterDescription
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = "http://gke-x.goog"
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
		return d
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)

	if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
		t.Fatal("RoundTripCluster used an http:// endpoint")
	}
}

func TestRoundTripRejectsUntrustedCertificate(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		d := ipEndpoint(gke)()
		d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(selfSignedCAPEM(t))
		return d
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)

	if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
		t.Fatal("RoundTripCluster trusted a certificate the cluster CA did not sign")
	}
	if got := gke.requests(); len(got) != 0 {
		t.Errorf("GKE API server saw %q", got)
	}
}

// An upgrade must reach the API server over HTTP/1.1 even with an HTTP/2 connection to it
// pooled, and come back with a body the reverse proxy can splice.
func TestRoundTripUpgradeOverHTTP1(t *testing.T) {
	for _, clusterID := range []string{k8sapiproxy.InClusterID, testClusterID} {
		t.Run(clusterID, func(t *testing.T) {
			upgradeServer := func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Upgrade") == "" {
					_, _ = io.WriteString(w, "ok")
					return
				}
				conn, rw, err := http.NewResponseController(w).Hijack()
				if err != nil {
					http.Error(w, err.Error(), http.StatusHTTPVersionNotSupported)
					return
				}
				defer func() { _ = conn.Close() }()
				_, _ = rw.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: SPDY/3.1\r\n\r\n")
				_ = rw.Flush()
				line, _ := rw.ReadString('\n')
				_, _ = rw.WriteString("echo " + line)
				_ = rw.Flush()
			}
			inCluster := newFakeAPIServer(t, upgradeServer)
			gke := newFakeAPIServer(t, upgradeServer)
			api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
			tr := newTestTransport(t, inCluster, nil, api, nil)
			server := gke
			if clusterID == k8sapiproxy.InClusterID {
				server = inCluster
			}

			if _, err := roundTrip(t, tr, clusterID, "/api"); err != nil {
				t.Fatalf("RoundTripCluster: %v", err)
			}
			req := httptest.NewRequest(http.MethodPost, "/api/v1/namespaces/default/pods/p/exec", nil)
			req.RequestURI = ""
			req.URL.Scheme, req.URL.Host, req.Host = "", "", ""
			req.Header.Set("Connection", "Upgrade")
			req.Header.Set("Upgrade", "SPDY/3.1")
			resp, err := tr.RoundTripCluster(context.Background(), clusterID, req)
			if err != nil {
				t.Fatalf("RoundTripCluster(upgrade): %v", err)
			}
			defer func() { _ = resp.Body.Close() }()
			server.mu.Lock()
			protos := append([]string(nil), server.protos...)
			server.mu.Unlock()
			if len(protos) != 2 || protos[0] != "HTTP/2.0" || protos[1] != "HTTP/1.1" {
				t.Errorf("protocols = %q, want HTTP/2.0 for the request and HTTP/1.1 for the upgrade", protos)
			}
			if resp.StatusCode != http.StatusSwitchingProtocols {
				t.Fatalf("status = %d, want 101", resp.StatusCode)
			}
			stream, ok := resp.Body.(io.ReadWriteCloser)
			if !ok {
				t.Fatalf("101 body is %T, not an io.ReadWriteCloser", resp.Body)
			}
			if _, err := io.WriteString(stream, "hello\n"); err != nil {
				t.Fatalf("write: %v", err)
			}
			got := make([]byte, len("echo hello\n"))
			if _, err := io.ReadFull(stream, got); err != nil || string(got) != "echo hello\n" {
				t.Errorf("read %q, %v", got, err)
			}
		})
	}
}

// testCertBundle holds a generated CA PEM and a leaf TLS certificate for 127.0.0.1 signed by it.
type testCertBundle struct {
	caPEM []byte
	cert  tls.Certificate
}

func newTestCertBundle(t testing.TB, cn string) testCertBundle {
	t.Helper()
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	caTmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: cn + "-ca"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		KeyUsage:              x509.KeyUsageCertSign,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		t.Fatal(err)
	}
	caCert, err := x509.ParseCertificate(caDER)
	if err != nil {
		t.Fatal(err)
	}
	leafKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	leafTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: cn},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
		DNSNames:     []string{"localhost"},
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leafTmpl, caCert, &leafKey.PublicKey, caKey)
	if err != nil {
		t.Fatal(err)
	}
	return testCertBundle{
		caPEM: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER}),
		cert: tls.Certificate{
			Certificate: [][]byte{leafDER, caDER},
			PrivateKey:  leafKey,
		},
	}
}

// newMultiClusterContainerAPI describes each cluster via fn(clusterName) where the path is
// /v1/projects/proj/locations/us-central1/clusters/<clusterName>.
func newMultiClusterContainerAPI(t *testing.T, fn func(name string) (clusterDescription, bool)) *fakeContainerAPI {
	t.Helper()
	const prefix = "/v1/projects/proj/locations/us-central1/clusters/"
	f := &fakeContainerAPI{}
	f.Server = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer "+testToken {
			http.Error(w, "unauthenticated", http.StatusUnauthorized)
			return
		}
		name, ok := strings.CutPrefix(r.URL.Path, prefix)
		if !ok || name == "" {
			http.NotFound(w, r)
			return
		}
		desc, found := fn(name)
		if !found {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(desc)
	}))
	t.Cleanup(f.Close)
	return f
}

func assertExpiryHeapInvariants(t *testing.T, tr *Transport) {
	t.Helper()
	tr.mu.RLock()
	defer tr.mu.RUnlock()
	if len(tr.expiry) != len(tr.clusters) {
		t.Fatalf("len(expiry) = %d, len(clusters) = %d: must match", len(tr.expiry), len(tr.clusters))
	}
	for i, it := range tr.expiry {
		if it.index != i {
			t.Errorf("expiry[%d].index = %d, want %d", i, it.index, i)
		}
		entry, ok := tr.clusters[it.clusterID]
		if !ok {
			t.Errorf("expiry[%d] references missing cluster %q", i, it.clusterID)
		} else if entry.heapItem != it {
			t.Errorf("clusters[%q].heapItem does not match expiry[%d]", it.clusterID, i)
		} else if !entry.expires.Equal(it.expires) {
			t.Errorf("clusters[%q].expires = %v, expiry[%d].expires = %v", it.clusterID, entry.expires, i, it.expires)
		}
		if left := 2*i + 1; left < len(tr.expiry) && tr.expiry[left].expires.Before(it.expires) {
			t.Errorf("min-heap violated at parent %d (%v) > left %d (%v)", i, it.expires, left, tr.expiry[left].expires)
		}
		if right := 2*i + 2; right < len(tr.expiry) && tr.expiry[right].expires.Before(it.expires) {
			t.Errorf("min-heap violated at parent %d (%v) > right %d (%v)", i, it.expires, right, tr.expiry[right].expires)
		}
	}
	if len(tr.retiredExpiry) != len(tr.retired) {
		t.Fatalf("len(retiredExpiry) = %d, len(retired) = %d: must match", len(tr.retiredExpiry), len(tr.retired))
	}
	for i, it := range tr.retiredExpiry {
		if it.index != i {
			t.Errorf("retiredExpiry[%d].index = %d, want %d", i, it.index, i)
		}
		ret, ok := tr.retired[it.clusterID]
		if !ok {
			t.Errorf("retiredExpiry[%d] references missing retired cluster %q", i, it.clusterID)
		} else if ret.heapItem != it {
			t.Errorf("retired[%q].heapItem does not match retiredExpiry[%d]", it.clusterID, i)
		}
		if _, inActive := tr.clusters[it.clusterID]; inActive {
			t.Errorf("cluster %q present in both clusters and retired", it.clusterID)
		}
		if left := 2*i + 1; left < len(tr.retiredExpiry) && tr.retiredExpiry[left].expires.Before(it.expires) {
			t.Errorf("retired min-heap violated at parent %d (%v) > left %d (%v)", i, it.expires, left, tr.retiredExpiry[left].expires)
		}
		if right := 2*i + 2; right < len(tr.retiredExpiry) && tr.retiredExpiry[right].expires.Before(it.expires) {
			t.Errorf("retired min-heap violated at parent %d (%v) > right %d (%v)", i, it.expires, right, tr.retiredExpiry[right].expires)
		}
	}
	wantRefs := make(map[idleCloser]int)
	countRT := func(rt *roundTrippers) {
		if rt == nil {
			return
		}
		if rt.rtCloser != nil {
			wantRefs[rt.rtCloser]++
		}
		if rt.upgradeCloser != nil {
			wantRefs[rt.upgradeCloser]++
		}
	}
	countRT(tr.inClusterRT)
	for _, entry := range tr.clusters {
		countRT(entry.rt)
	}
	for _, ret := range tr.retired {
		countRT(ret.rt)
	}
	if len(tr.closerRefs) != len(wantRefs) {
		t.Errorf("len(closerRefs) = %d, want %d", len(tr.closerRefs), len(wantRefs))
	}
	for c, want := range wantRefs {
		if got := tr.closerRefs[c]; got != want {
			t.Errorf("closerRefs[%p] = %d, want %d", c, got, want)
		}
	}
}

func TestRoundTripReusesUnchangedTransportAcrossTTLExpiry(t *testing.T) {
	for _, tc := range []struct {
		name           string
		viaRetiredPool bool
		dns            bool
	}{
		{"IP endpoint direct refresh", false, false},
		{"IP endpoint via retired pool", true, false},
		{"DNS endpoint via retired pool", true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			inCluster := newFakeAPIServer(t, nil)
			gke := newFakeAPIServer(t, nil)
			yes := true
			api := newMultiClusterContainerAPI(t, func(name string) (clusterDescription, bool) {
				if tc.dns && name == "c1" {
					var d clusterDescription
					d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = strings.TrimPrefix(gke.URL, "https://")
					d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
					return d, true
				}
				return ipEndpoint(gke)(), true
			})
			tr := newTestTransport(t, inCluster, gke, api, nil)
			clock := useFakeClock(tr)

			if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("initial RoundTripCluster = %v, %v", resp, err)
			}
			entryBefore, err := tr.cluster(context.Background(), testClusterID)
			if err != nil {
				t.Fatalf("cluster before TTL: %v", err)
			}

			clock.advance(defaultEndpointTTL)
			if tc.viaRetiredPool {
				// Another cluster's store() pops expired c1 from clusters into retired.
				if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c2", "/api"); err != nil || resp.StatusCode != http.StatusOK {
					t.Fatalf("peer cluster RoundTripCluster = %v, %v", resp, err)
				}
				tr.mu.RLock()
				_, inClusters := tr.clusters[testClusterID]
				_, inRetired := tr.retired[testClusterID]
				tr.mu.RUnlock()
				if inClusters || !inRetired {
					t.Fatalf("after peer store: inClusters=%v, inRetired=%v; want false, true", inClusters, inRetired)
				}
			}

			if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("refreshed RoundTripCluster = %v, %v", resp, err)
			}
			entryAfter, err := tr.cluster(context.Background(), testClusterID)
			if err != nil {
				t.Fatalf("cluster after TTL: %v", err)
			}
			if entryAfter.rt != entryBefore.rt {
				t.Errorf("unchanged endpoint rebuilt *roundTrippers: before=%p, after=%p", entryBefore.rt, entryAfter.rt)
			}
			tr.mu.RLock()
			_, stillRetired := tr.retired[testClusterID]
			tr.mu.RUnlock()
			if stillRetired {
				t.Errorf("cluster %q remained in retired pool after refresh", testClusterID)
			}
			assertExpiryHeapInvariants(t, tr)
		})
	}
}

func TestRoundTripRebuildsTransportOnCARotation(t *testing.T) {
	for _, viaRetired := range []bool{false, true} {
		name := "direct expiry"
		if viaRetired {
			name = "via retired pool"
		}
		t.Run(name, func(t *testing.T) {
			inCluster := newFakeAPIServer(t, nil)
			ca1 := newTestCertBundle(t, "ca1")
			ca2 := newTestCertBundle(t, "ca2")

			var activeCert atomic.Pointer[tls.Certificate]
			activeCert.Store(&ca1.cert)

			connClosed := make(chan struct{}, 4)
			var trackedConn atomic.Pointer[net.Conn]
			gke := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				_, _ = io.WriteString(w, "ok")
			}))
			gke.EnableHTTP2 = true
			gke.TLS = &tls.Config{
				GetConfigForClient: func(*tls.ClientHelloInfo) (*tls.Config, error) {
					return &tls.Config{
						Certificates: []tls.Certificate{*activeCert.Load()},
						NextProtos:   []string{"h2", "http/1.1"},
					}, nil
				},
				NextProtos: []string{"h2", "http/1.1"},
			}
			gke.Config.ConnState = func(c net.Conn, state http.ConnState) {
				switch state {
				case http.StateNew:
					trackedConn.CompareAndSwap(nil, &c)
				case http.StateClosed:
					if first := trackedConn.Load(); first != nil && *first == c {
						select {
						case connClosed <- struct{}{}:
						default:
						}
					}
				}
			}
			gke.StartTLS()
			t.Cleanup(gke.Close)

			var activeCA atomic.Pointer[[]byte]
			activeCA.Store(&ca1.caPEM)
			gkeHost := strings.TrimPrefix(gke.URL, "https://")
			peer := newFakeAPIServer(t, nil)

			api := newMultiClusterContainerAPI(t, func(clusterName string) (clusterDescription, bool) {
				if clusterName == "c2" {
					return ipEndpoint(peer)(), true
				}
				var d clusterDescription
				d.Endpoint = gkeHost
				d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(*activeCA.Load())
				return d, true
			})
			tr := newTestTransport(t, inCluster, nil, api, nil)
			clock := useFakeClock(tr)

			if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("CA1 RoundTripCluster = %v, %v", resp, err)
			}
			entry1, err := tr.cluster(context.Background(), testClusterID)
			if err != nil {
				t.Fatalf("cluster before CA rotation: %v", err)
			}
			if entry1.rt.rtCloser == nil || entry1.rt.upgradeCloser == nil {
				t.Fatalf("entry1.rt closers = (%v, %v); both rtCloser and upgradeCloser must be populated for IP endpoints",
					entry1.rt.rtCloser, entry1.rt.upgradeCloser)
			}

			// Rotate server certificate and Container API CA while keeping identical URL and dns=false.
			activeCert.Store(&ca2.cert)
			activeCA.Store(&ca2.caPEM)
			clock.advance(defaultEndpointTTL)

			if viaRetired {
				if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c2", "/api"); err != nil || resp.StatusCode != http.StatusOK {
					t.Fatalf("peer RoundTripCluster = %v, %v", resp, err)
				}
			}

			if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("CA2 RoundTripCluster = %v, %v", resp, err)
			}
			entry2, err := tr.cluster(context.Background(), testClusterID)
			if err != nil {
				t.Fatalf("cluster after CA rotation: %v", err)
			}
			if entry2.rt == entry1.rt {
				t.Fatalf("CA rotation reused *roundTrippers %p; want a new transport", entry1.rt)
			}
			select {
			case <-connClosed:
			case <-time.After(5 * time.Second):
				t.Fatal("old CA1 transport idle connection was not closed after CA rotation")
			}
			// Confirm the old transport rejects the rotated CA2 server on a new connection.
			probeReq := httptest.NewRequest(http.MethodGet, gke.URL+"/api", nil)
			probeReq.RequestURI = ""
			if resp, err := entry1.rt.forRequest(probeReq).RoundTrip(probeReq); err == nil {
				_ = resp.Body.Close()
				t.Fatal("old CA1 transport unexpectedly trusted the CA2 server")
			}
			assertExpiryHeapInvariants(t, tr)
		})
	}
}

func TestRoundTripRebuildsTransportOnURLRotation(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	shared := newTestCertBundle(t, "shared-ca")

	startWithSharedCA := func() (*fakeAPIServer, <-chan struct{}) {
		closed := make(chan struct{}, 4)
		var firstConn atomic.Pointer[net.Conn]
		s := &fakeAPIServer{}
		s.Server = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			s.mu.Lock()
			s.seen = append(s.seen, r.URL.Path)
			s.mu.Unlock()
			_, _ = io.WriteString(w, "ok")
		}))
		s.EnableHTTP2 = true
		s.TLS = &tls.Config{
			Certificates: []tls.Certificate{shared.cert},
			NextProtos:   []string{"h2", "http/1.1"},
		}
		s.Config.ConnState = func(c net.Conn, state http.ConnState) {
			switch state {
			case http.StateNew:
				firstConn.CompareAndSwap(nil, &c)
			case http.StateClosed:
				if fc := firstConn.Load(); fc != nil && *fc == c {
					select {
					case closed <- struct{}{}:
					default:
					}
				}
			}
		}
		s.StartTLS()
		t.Cleanup(s.Close)
		return s, closed
	}

	gke1, gke1Closed := startWithSharedCA()
	gke2, _ := startWithSharedCA()
	peer := newFakeAPIServer(t, nil)

	var targetHost atomic.Value
	targetHost.Store(strings.TrimPrefix(gke1.URL, "https://"))
	sharedCAB64 := base64.StdEncoding.EncodeToString(shared.caPEM)

	api := newMultiClusterContainerAPI(t, func(clusterName string) (clusterDescription, bool) {
		if clusterName == "c2" {
			return ipEndpoint(peer)(), true
		}
		var d clusterDescription
		d.Endpoint = targetHost.Load().(string)
		d.MasterAuth.ClusterCACertificate = sharedCAB64
		return d, true
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)
	clock := useFakeClock(tr)

	if resp, err := roundTrip(t, tr, testClusterID, "/first"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("gke1 RoundTripCluster = %v, %v", resp, err)
	}
	entry1, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster before URL rotation: %v", err)
	}

	// Rotate endpoint host/port while keeping identical CA and dns=false, after retiring c1.
	targetHost.Store(strings.TrimPrefix(gke2.URL, "https://"))
	clock.advance(defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c2", "/peer"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("peer RoundTripCluster = %v, %v", resp, err)
	}

	if resp, err := roundTrip(t, tr, testClusterID, "/second"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("gke2 RoundTripCluster = %v, %v", resp, err)
	}
	entry2, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster after URL rotation: %v", err)
	}
	if entry2.rt == entry1.rt {
		t.Fatalf("URL rotation reused *roundTrippers %p; want a new transport", entry1.rt)
	}
	if got := gke1.requests(); len(got) != 1 || got[0] != "/first" {
		t.Errorf("gke1 saw %q, want [/first]", got)
	}
	if got := gke2.requests(); len(got) != 1 || got[0] != "/second" {
		t.Errorf("gke2 saw %q, want [/second]", got)
	}
	// Because gke1 and gke2 share the exact same CA, client-go's tlsTransportCache returns the
	// same underlying *http.Transport for entry2.rt as entry1.rt; refcounting must keep that
	// shared transport open rather than closing idle connections on the active transport.
	if entry1.rt.rtCloser == nil || entry1.rt.rtCloser != entry2.rt.rtCloser {
		t.Fatalf("expected shared underlying rtCloser across same-CA URL rotation: before=%v after=%v",
			entry1.rt.rtCloser, entry2.rt.rtCloser)
	}
	if entry1.rt.upgradeCloser == nil || entry1.rt.upgradeCloser != entry2.rt.upgradeCloser {
		t.Fatalf("expected shared underlying upgradeCloser across same-CA URL rotation: before=%v after=%v",
			entry1.rt.upgradeCloser, entry2.rt.upgradeCloser)
	}
	tr.mu.RLock()
	rtRefs := tr.closerRefs[entry2.rt.rtCloser]
	tr.mu.RUnlock()
	if rtRefs != 1 {
		t.Errorf("closerRefs[shared rtCloser] = %d, want 1", rtRefs)
	}
	select {
	case <-gke1Closed:
		t.Fatal("shared underlying transport had CloseIdleConnections called while still referenced by entry2")
	default:
	}
	assertExpiryHeapInvariants(t, tr)
}

func TestRoundTripRebuildsTransportOnIPDNSFlip(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	gkeHost := strings.TrimPrefix(gke.URL, "https://")
	yes := true

	var useDNS atomic.Bool
	api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		if useDNS.Load() {
			var d clusterDescription
			d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = gkeHost
			d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
			return d
		}
		return ipEndpoint(gke)()
	})
	// Use identical host and identical CA bytes for both IP and DNS modes so this proves the
	// dns mode flag itself forces a fresh *roundTrippers on every IP <-> DNS flip.
	tr := newTestTransport(t, inCluster, gke, api, nil)
	clock := useFakeClock(tr)

	if resp, err := roundTrip(t, tr, testClusterID, "/ip-1"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("IP mode RoundTripCluster = %v, %v", resp, err)
	}
	entryIP1, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster (IP 1): %v", err)
	}

	// Flip IP -> DNS.
	useDNS.Store(true)
	clock.advance(defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, testClusterID, "/dns-1"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("DNS mode RoundTripCluster = %v, %v", resp, err)
	}
	entryDNS, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster (DNS): %v", err)
	}
	if entryDNS.rt == entryIP1.rt {
		t.Fatalf("IP -> DNS flip reused *roundTrippers %p; want a new transport", entryIP1.rt)
	}

	// Flip DNS -> IP.
	useDNS.Store(false)
	clock.advance(defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, testClusterID, "/ip-2"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("IP mode RoundTripCluster (2) = %v, %v", resp, err)
	}
	entryIP2, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster (IP 2): %v", err)
	}
	if entryIP2.rt == entryDNS.rt {
		t.Fatalf("DNS -> IP flip reused *roundTrippers %p; want a new transport", entryDNS.rt)
	}
	// Verify production DNS endpoints (dnsCAData == nil, system roots) leave both rtCloser and
	// upgradeCloser nil so evicting one DNS cluster never closes idle connections on
	// http.DefaultTransport or client-go's shared empty-CA http/1.1 transport.
	prodDNSAPI := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		var d clusterDescription
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = gkeHost
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
		return d
	})
	prodTr := newTestTransport(t, inCluster, nil, prodDNSAPI, nil)
	prodEntry, err := prodTr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("prod DNS cluster: %v", err)
	}
	if prodEntry.rt.rtCloser != nil || prodEntry.rt.upgradeCloser != nil {
		t.Errorf("production DNS endpoint closers = (%v, %v), want (nil, nil)", prodEntry.rt.rtCloser, prodEntry.rt.upgradeCloser)
	}
	if got := unwrapIdleCloser(&oauth2.Transport{Base: http.DefaultTransport}); got != nil {
		t.Errorf("unwrapIdleCloser(http.DefaultTransport) = %T, want nil", got)
	}
	assertExpiryHeapInvariants(t, tr)
	assertExpiryHeapInvariants(t, prodTr)
}

func TestRoundTripClosesIdleTransportOnRediscoveryFailure(t *testing.T) {
	for _, viaRetired := range []bool{false, true} {
		name := "direct expiry"
		if viaRetired {
			name = "via retired pool"
		}
		t.Run(name, func(t *testing.T) {
			inCluster := newFakeAPIServer(t, nil)
			bundle := newTestCertBundle(t, "fail-refresh")
			connClosed := make(chan struct{}, 4)
			var firstConn atomic.Pointer[net.Conn]

			gke := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				_, _ = io.WriteString(w, "ok")
			}))
			gke.EnableHTTP2 = true
			gke.TLS = &tls.Config{
				Certificates: []tls.Certificate{bundle.cert},
				NextProtos:   []string{"h2", "http/1.1"},
			}
			gke.Config.ConnState = func(c net.Conn, state http.ConnState) {
				switch state {
				case http.StateNew:
					firstConn.CompareAndSwap(nil, &c)
				case http.StateClosed:
					if fc := firstConn.Load(); fc != nil && *fc == c {
						select {
						case connClosed <- struct{}{}:
						default:
						}
					}
				}
			}
			gke.StartTLS()
			t.Cleanup(gke.Close)

			peer := newFakeAPIServer(t, nil)
			gkeHost := strings.TrimPrefix(gke.URL, "https://")
			caB64 := base64.StdEncoding.EncodeToString(bundle.caPEM)
			var failDescribe atomic.Bool

			api := newMultiClusterContainerAPI(t, func(clusterName string) (clusterDescription, bool) {
				if clusterName == "c2" {
					return ipEndpoint(peer)(), true
				}
				if failDescribe.Load() {
					return clusterDescription{}, false
				}
				var d clusterDescription
				d.Endpoint = gkeHost
				d.MasterAuth.ClusterCACertificate = caB64
				return d, true
			})
			tr := newTestTransport(t, inCluster, nil, api, nil)
			clock := useFakeClock(tr)

			if resp, err := roundTrip(t, tr, testClusterID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("initial RoundTripCluster = %v, %v", resp, err)
			}
			assertExpiryHeapInvariants(t, tr)

			failDescribe.Store(true)
			clock.advance(defaultEndpointTTL)
			if viaRetired {
				if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c2", "/api"); err != nil || resp.StatusCode != http.StatusOK {
					t.Fatalf("peer RoundTripCluster = %v, %v", resp, err)
				}
			}

			if _, err := roundTrip(t, tr, testClusterID, "/api"); err == nil {
				t.Fatal("RoundTripCluster succeeded after cluster disappeared from Container API")
			}
			select {
			case <-connClosed:
			case <-time.After(5 * time.Second):
				t.Fatal("old transport idle connection was not closed after rediscovery failure")
			}
			tr.mu.RLock()
			_, stillRetired := tr.retired[testClusterID]
			tr.mu.RUnlock()
			if stillRetired {
				t.Errorf("cluster %q remained in retired pool after rediscovery failure", testClusterID)
			}
			assertExpiryHeapInvariants(t, tr)
		})
	}
}

func TestRoundTripRebuildsTransportOnIPDNSFlipDistinctServers(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	ipBundle := newTestCertBundle(t, "ip-ep")
	dnsBundle := newTestCertBundle(t, "dns-ep")

	startWithBundle := func(b testCertBundle) *fakeAPIServer {
		s := &fakeAPIServer{}
		s.Server = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			s.mu.Lock()
			s.seen = append(s.seen, r.URL.Path)
			s.mu.Unlock()
			_, _ = io.WriteString(w, "ok")
		}))
		s.EnableHTTP2 = true
		s.TLS = &tls.Config{
			Certificates: []tls.Certificate{b.cert},
			NextProtos:   []string{"h2", "http/1.1"},
		}
		s.StartTLS()
		t.Cleanup(s.Close)
		return s
	}

	gkeIP := startWithBundle(ipBundle)
	gkeDNS := startWithBundle(dnsBundle)
	peer := newFakeAPIServer(t, nil)
	ipHost := strings.TrimPrefix(gkeIP.URL, "https://")
	dnsHost := strings.TrimPrefix(gkeDNS.URL, "https://")
	ipCAB64 := base64.StdEncoding.EncodeToString(ipBundle.caPEM)
	yes := true

	var useDNS atomic.Bool
	api := newMultiClusterContainerAPI(t, func(clusterName string) (clusterDescription, bool) {
		if clusterName == "c2" {
			return ipEndpoint(peer)(), true
		}
		var d clusterDescription
		d.Endpoint = ipHost
		d.MasterAuth.ClusterCACertificate = ipCAB64
		if useDNS.Load() {
			d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = dnsHost
			d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
		}
		return d, true
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)
	tr.dnsCAData = dnsBundle.caPEM
	clock := useFakeClock(tr)

	if resp, err := roundTrip(t, tr, testClusterID, "/via-ip"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("IP RoundTripCluster = %v, %v", resp, err)
	}
	entryIP, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster (IP): %v", err)
	}

	// Flip IP -> DNS via retired pool.
	useDNS.Store(true)
	clock.advance(defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c2", "/peer"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("peer RoundTripCluster = %v, %v", resp, err)
	}
	if resp, err := roundTrip(t, tr, testClusterID, "/via-dns"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("DNS RoundTripCluster = %v, %v", resp, err)
	}
	entryDNS, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster (DNS): %v", err)
	}
	if entryDNS.rt == entryIP.rt {
		t.Fatalf("IP -> DNS flip reused *roundTrippers %p", entryIP.rt)
	}
	if got := gkeIP.requests(); len(got) != 1 || got[0] != "/via-ip" {
		t.Errorf("gkeIP saw %q, want [/via-ip]", got)
	}
	if got := gkeDNS.requests(); len(got) != 1 || got[0] != "/via-dns" {
		t.Errorf("gkeDNS saw %q, want [/via-dns]", got)
	}
	assertExpiryHeapInvariants(t, tr)
}

func TestRoundTripConcurrentTTLWaveRefresh(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	const numClusters = 64
	gkeHost := strings.TrimPrefix(gke.URL, "https://")
	serverCA := gke.caPEM()
	descs := make(map[string]clusterDescription, numClusters)
	ids := make([]string, numClusters)
	for i := range numClusters {
		name := fmt.Sprintf("c%d", i)
		ids[i] = "gke_proj_us-central1_" + name
		// Give each cluster a distinct CAData (like production GKE) so closerRefs starts at 1
		// per transport rather than sharing one cached transport across all 64 clusters.
		bundle := append(append([]byte(nil), serverCA...), uniqueCACertPEM(t, key, int64(i+1))...)
		var d clusterDescription
		d.Endpoint = gkeHost
		d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(bundle)
		descs[name] = d
	}
	api := newMultiClusterContainerAPI(t, func(name string) (clusterDescription, bool) {
		d, ok := descs[name]
		return d, ok
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)
	clock := useFakeClock(tr)

	initialRT := make([]*roundTrippers, numClusters)
	for i := range numClusters {
		entry, err := tr.cluster(context.Background(), ids[i])
		if err != nil {
			t.Fatalf("initial cluster(%q): %v", ids[i], err)
		}
		initialRT[i] = entry.rt
	}
	assertExpiryHeapInvariants(t, tr)

	// Expire all clusters at once and refresh concurrently.
	clock.advance(defaultEndpointTTL)
	var wg sync.WaitGroup
	errs := make(chan error, numClusters)
	for i := range numClusters {
		wg.Go(func() {
			entry, err := tr.cluster(context.Background(), ids[i])
			if err != nil {
				errs <- fmt.Errorf("refresh %s: %w", ids[i], err)
				return
			}
			if entry.rt != initialRT[i] {
				errs <- fmt.Errorf("refresh %s rebuilt *roundTrippers: before=%p after=%p", ids[i], initialRT[i], entry.rt)
			}
		})
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Error(err)
	}
	assertExpiryHeapInvariants(t, tr)
	tr.mu.RLock()
	retiredLeft := len(tr.retired)
	tr.mu.RUnlock()
	if retiredLeft != 0 {
		t.Errorf("len(retired) after full wave refresh = %d, want 0", retiredLeft)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// uniqueCACertPEM generates a distinct self-signed CA PEM keyed by serial using a shared key so
// fleet-scale tests and benchmarks can assign each cluster a unique CAData quickly.
func uniqueCACertPEM(t testing.TB, key *ecdsa.PrivateKey, serial int64) []byte {
	t.Helper()
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(serial),
		Subject:               pkix.Name{CommonName: fmt.Sprintf("bench-ca-%d", serial)},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		KeyUsage:              x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
}

func BenchmarkClusterTTLWaveRefresh(b *testing.B) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		b.Fatal(err)
	}

	b.Run("Resolve_2500Clusters", func(b *testing.B) {
		const numClusters = 2500
		inCluster := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = io.WriteString(w, "ok")
		}))
		b.Cleanup(inCluster.Close)
		inClusterCA := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: inCluster.Certificate().Raw})

		ids := make([]string, numClusters)
		payloads := make(map[string][]byte, numClusters)
		for i := range numClusters {
			name := fmt.Sprintf("c%d", i)
			ids[i] = "gke_proj_us-central1_" + name
			var d clusterDescription
			d.Endpoint = fmt.Sprintf("10.0.%d.%d:443", i/256, i%256)
			d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(uniqueCACertPEM(b, key, int64(i+1)))
			raw, err := json.Marshal(d)
			if err != nil {
				b.Fatal(err)
			}
			payloads["/v1/projects/proj/locations/us-central1/clusters/"+name] = raw
		}

		tr, err := New(context.Background(), Config{
			InCluster: &rest.Config{
				Host:            inCluster.URL,
				BearerToken:     testSAToken,
				TLSClientConfig: rest.TLSClientConfig{CAData: inClusterCA},
			},
			TokenSource:     oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
			ContainerAPIURL: "https://container.bench.local",
		})
		if err != nil {
			b.Fatalf("New: %v", err)
		}
		tr.discovery.Transport.(*oauth2.Transport).Base = roundTripFunc(func(req *http.Request) (*http.Response, error) {
			body, ok := payloads[req.URL.Path]
			if !ok {
				return &http.Response{
					StatusCode: http.StatusNotFound,
					Body:       io.NopCloser(bytes.NewReader(nil)),
					Header:     make(http.Header),
				}, nil
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Body:       io.NopCloser(bytes.NewReader(body)),
				Header:     make(http.Header),
			}, nil
		})
		clock := useFakeClock(tr)

		// Warmup: resolve all 2,500 clusters once so they are cached.
		// Track pointer identities as uintptr so the benchmark does not pin evicted transports
		// against client-go's weak-pointer TLS transport cache GC.
		ctx := context.Background()
		prevRT := make([]uintptr, numClusters)
		for i, id := range ids {
			entry, err := tr.cluster(ctx, id)
			if err != nil {
				b.Fatalf("warmup cluster(%q): %v", id, err)
			}
			prevRT[i] = reflect.ValueOf(entry.rt).Pointer()
		}

		var rebuilt int64
		b.ReportAllocs()
		b.ResetTimer()
		for range b.N {
			clock.advance(defaultEndpointTTL)
			for i, id := range ids {
				entry, err := tr.cluster(ctx, id)
				if err != nil {
					b.Fatalf("refresh cluster(%q): %v", id, err)
				}
				ptr := reflect.ValueOf(entry.rt).Pointer()
				if ptr != prevRT[i] {
					rebuilt++
					prevRT[i] = ptr
				}
			}
		}
		b.StopTimer()
		b.ReportMetric(float64(rebuilt)/float64(b.N), "rebuilt-transports/wave")
	})

	b.Run("RoundTripTLS_500Clusters", func(b *testing.B) {
		const numClusters = 500
		inCluster := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = io.WriteString(w, "ok")
		}))
		b.Cleanup(inCluster.Close)
		inClusterCA := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: inCluster.Certificate().Raw})

		var newConns atomic.Int64
		gke := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = io.WriteString(w, "ok")
		}))
		gke.EnableHTTP2 = true
		gke.Config.ConnState = func(_ net.Conn, state http.ConnState) {
			if state == http.StateNew {
				newConns.Add(1)
			}
		}
		gke.StartTLS()
		b.Cleanup(gke.Close)
		serverCA := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: gke.Certificate().Raw})
		gkeHost := strings.TrimPrefix(gke.URL, "https://")

		ids := make([]string, numClusters)
		payloads := make(map[string][]byte, numClusters)
		for i := range numClusters {
			name := fmt.Sprintf("c%d", i)
			ids[i] = "gke_proj_us-central1_" + name
			// Combine the shared server CA with a unique per-cluster CA so each cluster has a
			// distinct CAData (and thus its own client-go TLS cache entry) while verifying gke.
			bundle := append(append([]byte(nil), serverCA...), uniqueCACertPEM(b, key, int64(10000+i))...)
			var d clusterDescription
			d.Endpoint = gkeHost
			d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(bundle)
			raw, err := json.Marshal(d)
			if err != nil {
				b.Fatal(err)
			}
			payloads["/v1/projects/proj/locations/us-central1/clusters/"+name] = raw
		}

		tr, err := New(context.Background(), Config{
			InCluster: &rest.Config{
				Host:            inCluster.URL,
				BearerToken:     testSAToken,
				TLSClientConfig: rest.TLSClientConfig{CAData: inClusterCA},
			},
			TokenSource:     oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
			ContainerAPIURL: "https://container.bench.local",
		})
		if err != nil {
			b.Fatalf("New: %v", err)
		}
		tr.discovery.Transport.(*oauth2.Transport).Base = roundTripFunc(func(req *http.Request) (*http.Response, error) {
			body, ok := payloads[req.URL.Path]
			if !ok {
				return &http.Response{
					StatusCode: http.StatusNotFound,
					Body:       io.NopCloser(bytes.NewReader(nil)),
					Header:     make(http.Header),
				}, nil
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Body:       io.NopCloser(bytes.NewReader(body)),
				Header:     make(http.Header),
			}, nil
		})
		clock := useFakeClock(tr)

		ctx := context.Background()
		send := func(id string) {
			req := httptest.NewRequest(http.MethodGet, "/api", nil)
			req.RequestURI = ""
			req.URL.Scheme, req.URL.Host, req.Host = "", "", ""
			resp, err := tr.RoundTripCluster(ctx, id, req)
			if err != nil {
				b.Fatalf("RoundTripCluster(%q): %v", id, err)
			}
			_, _ = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
		}

		prevRT := make([]uintptr, numClusters)
		for i, id := range ids {
			send(id)
			entry, err := tr.cluster(ctx, id)
			if err != nil {
				b.Fatalf("warmup cluster(%q): %v", id, err)
			}
			prevRT[i] = reflect.ValueOf(entry.rt).Pointer()
		}

		newConns.Store(0)
		var rebuilt int64
		b.ReportAllocs()
		b.ResetTimer()
		for range b.N {
			clock.advance(defaultEndpointTTL)
			// Refresh cluster 0 first and run GC once to simulate a GC cycle landing during a
			// multi-second fleet TTL wave after expired cluster entries are pruned from clusters.
			send(ids[0])
			entry0, err := tr.cluster(ctx, ids[0])
			if err != nil {
				b.Fatalf("refresh cluster(%q): %v", ids[0], err)
			}
			if ptr := reflect.ValueOf(entry0.rt).Pointer(); ptr != prevRT[0] {
				rebuilt++
				prevRT[0] = ptr
			}
			b.StopTimer()
			runtime.GC()
			b.StartTimer()
			for i := 1; i < numClusters; i++ {
				id := ids[i]
				send(id)
				entry, err := tr.cluster(ctx, id)
				if err != nil {
					b.Fatalf("refresh cluster(%q): %v", id, err)
				}
				if ptr := reflect.ValueOf(entry.rt).Pointer(); ptr != prevRT[i] {
					rebuilt++
					prevRT[i] = ptr
				}
			}
		}
		b.StopTimer()
		b.ReportMetric(float64(rebuilt)/float64(b.N), "rebuilt-transports/wave")
		b.ReportMetric(float64(newConns.Load())/float64(b.N), "new-tls-conns/wave")
	})
}

type spyIdleCloser struct {
	closed atomic.Int32
}

func (s *spyIdleCloser) CloseIdleConnections() {
	s.closed.Add(1)
}

func TestTransportRetiredPoolBoundsAndExpiryHeap(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	api := newMultiClusterContainerAPI(t, func(string) (clusterDescription, bool) {
		return ipEndpoint(gke)(), true
	})
	tr := newTestTransport(t, inCluster, nil, api, nil)
	tr.maxRetired = 3
	clock := useFakeClock(tr)

	type spyPair struct {
		rt, upgrade *spyIdleCloser
	}
	installSpies := func(id string) spyPair {
		pair := spyPair{rt: &spyIdleCloser{}, upgrade: &spyIdleCloser{}}
		tr.mu.Lock()
		defer tr.mu.Unlock()
		rt := tr.clusters[id].rt
		var unused []idleCloser
		tr.releaseRTLocked(rt, &unused)
		rt.rtCloser = pair.rt
		rt.upgradeCloser = pair.upgrade
		tr.retainRTLocked(rt)
		return pair
	}

	// Resolve c0..c5 at staggered 1-minute intervals so their expiry order is deterministic:
	// c0 is oldest and c5 is newest.
	spies := make(map[string]spyPair)
	for i := range 6 {
		id := fmt.Sprintf("gke_proj_us-central1_c%d", i)
		if resp, err := roundTrip(t, tr, id, "/api"); err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("RoundTripCluster(%q) = %v, %v", id, resp, err)
		}
		spies[id] = installSpies(id)
		clock.advance(time.Minute)
	}
	assertExpiryHeapInvariants(t, tr)

	// Advance so all 6 clusters are expired (c0 expired 9m ago, c5 expired 4m ago; all within
	// old.expires + endpointTTL) and store c6: retired pool caps at maxRetired=3 and must
	// evict oldest-first (c0, c1, c2) while retaining c3, c4, c5.
	clock.advance(defaultEndpointTTL - time.Minute)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c6", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(c6) = %v, %v", resp, err)
	}
	assertExpiryHeapInvariants(t, tr)

	tr.mu.RLock()
	retiredLen := len(tr.retired)
	for _, evicted := range []string{"gke_proj_us-central1_c0", "gke_proj_us-central1_c1", "gke_proj_us-central1_c2"} {
		if _, ok := tr.retired[evicted]; ok {
			t.Errorf("oldest cluster %q was not evicted by maxRetired cap", evicted)
		}
	}
	for _, kept := range []string{"gke_proj_us-central1_c3", "gke_proj_us-central1_c4", "gke_proj_us-central1_c5"} {
		if _, ok := tr.retired[kept]; !ok {
			t.Errorf("newer cluster %q was evicted instead of oldest-first", kept)
		}
	}
	survivingID := "gke_proj_us-central1_c5"
	survivingRT := tr.retired[survivingID].rt
	tr.mu.RUnlock()
	if retiredLen != 3 {
		t.Fatalf("len(retired) = %d, want 3 (bounded by maxRetired)", retiredLen)
	}
	for _, evicted := range []string{"gke_proj_us-central1_c0", "gke_proj_us-central1_c1", "gke_proj_us-central1_c2"} {
		if got := spies[evicted].rt.closed.Load(); got != 1 {
			t.Errorf("evicted cluster %q rtCloser count = %d, want 1", evicted, got)
		}
		if got := spies[evicted].upgrade.closed.Load(); got != 1 {
			t.Errorf("evicted cluster %q upgradeCloser count = %d, want 1", evicted, got)
		}
	}

	// Refreshing one surviving retired cluster reuses its *roundTrippers without closing either
	// rtCloser or upgradeCloser.
	if resp, err := roundTrip(t, tr, survivingID, "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(%q) = %v, %v", survivingID, resp, err)
	}
	refreshed, err := tr.cluster(context.Background(), survivingID)
	if err != nil {
		t.Fatalf("cluster(%q): %v", survivingID, err)
	}
	if refreshed.rt != survivingRT {
		t.Errorf("surviving retired cluster %q was not reused", survivingID)
	}
	if spies[survivingID].rt.closed.Load() != 0 || spies[survivingID].upgrade.closed.Load() != 0 {
		t.Errorf("reused retired cluster %q had CloseIdleConnections called", survivingID)
	}

	// Advance another endpointTTL so c3 and c4 pass old.expires + endpointTTL and trigger store:
	// c3 and c4 must be swept and closed (both rtCloser and upgradeCloser).
	clock.advance(defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_c7", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(c7) = %v, %v", resp, err)
	}
	assertExpiryHeapInvariants(t, tr)

	tr.mu.RLock()
	for _, swept := range []string{"gke_proj_us-central1_c3", "gke_proj_us-central1_c4"} {
		if _, ok := tr.retired[swept]; ok {
			t.Errorf("expired retired cluster %q was not swept after old.expires + endpointTTL", swept)
		}
	}
	tr.mu.RUnlock()
	for _, swept := range []string{"gke_proj_us-central1_c3", "gke_proj_us-central1_c4"} {
		if got := spies[swept].rt.closed.Load(); got != 1 {
			t.Errorf("swept retired cluster %q rtCloser count = %d, want 1", swept, got)
		}
		if got := spies[swept].upgrade.closed.Load(); got != 1 {
			t.Errorf("swept retired cluster %q upgradeCloser count = %d, want 1", swept, got)
		}
	}

	// Verify long-expired clusters (idle > 2*endpointTTL before any store runs) are dropped
	// directly with CloseIdleConnections instead of being revived into t.retired.
	clock.advance(3 * defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_stale", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(stale) = %v, %v", resp, err)
	}
	staleSpies := installSpies("gke_proj_us-central1_stale")
	clock.advance(2 * defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_fresh", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(fresh) = %v, %v", resp, err)
	}
	assertExpiryHeapInvariants(t, tr)
	tr.mu.RLock()
	_, staleInRetired := tr.retired["gke_proj_us-central1_stale"]
	tr.mu.RUnlock()
	if staleInRetired {
		t.Error("cluster idle for 2*endpointTTL was revived into t.retired instead of being dropped")
	}
	if staleSpies.rt.closed.Load() != 1 || staleSpies.upgrade.closed.Load() != 1 {
		t.Errorf("long-expired cluster close counts = (%d, %d), want (1, 1)",
			staleSpies.rt.closed.Load(), staleSpies.upgrade.closed.Load())
	}

	// Verify shared closer refcounting synchronously: when two clusters share one closer,
	// dropping the first leaves close count at 0, and dropping the second closes it once.
	sharedSpy := &spyIdleCloser{}
	attachShared := func(id string) {
		if resp, err := roundTrip(t, tr, id, "/api"); err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("RoundTripCluster(%q) = %v, %v", id, resp, err)
		}
		tr.mu.Lock()
		rt := tr.clusters[id].rt
		var unused []idleCloser
		tr.releaseRTLocked(rt, &unused)
		rt.rtCloser = sharedSpy
		rt.upgradeCloser = nil
		tr.retainRTLocked(rt)
		tr.mu.Unlock()
	}
	attachShared("gke_proj_us-central1_share1")
	clock.advance(defaultEndpointTTL / 2)
	attachShared("gke_proj_us-central1_share2")
	assertExpiryHeapInvariants(t, tr)
	// Advance to T + 2*endpointTTL: share1 is past old.expires+endpointTTL (dropped directly),
	// while share2 is only 0.5*endpointTTL past expiry (parked in retired), so sharedSpy stays
	// at refcount 1 and must not close yet.
	clock.advance(defaultEndpointTTL + defaultEndpointTTL/2)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_share3", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(share3) = %v, %v", resp, err)
	}
	assertExpiryHeapInvariants(t, tr)
	if got := sharedSpy.closed.Load(); got != 0 {
		t.Errorf("shared closer closed while share2 still in retired: count = %d, want 0", got)
	}
	// Advance another 0.5*endpointTTL: share2 is now past old.expires+endpointTTL and sweeps,
	// dropping sharedSpy refcount to 0 and closing it once.
	clock.advance(defaultEndpointTTL / 2)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_share4", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(share4) = %v, %v", resp, err)
	}
	assertExpiryHeapInvariants(t, tr)
	if got := sharedSpy.closed.Load(); got != 1 {
		t.Errorf("shared closer not closed after last holder dropped: count = %d, want 1", got)
	}

	// Verify forget() updates expiryHeap order, ignores stale resolved timestamps across an
	// unchanged TTL refresh, and only expires the forgotten cluster.
	clock.advance(2 * defaultEndpointTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_keep", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(keep) = %v, %v", resp, err)
	}
	clock.advance(2 * time.Minute)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_drop", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(drop) = %v, %v", resp, err)
	}
	dropEntry, err := tr.cluster(context.Background(), "gke_proj_us-central1_drop")
	if err != nil {
		t.Fatalf("cluster(drop): %v", err)
	}
	// A stale forget from before the current resolved timestamp must not shorten dropEntry.
	tr.forget("gke_proj_us-central1_drop", dropEntry.rt, dropEntry.resolved.Add(-defaultEndpointTTL))
	tr.mu.RLock()
	stillFullTTL := tr.clusters["gke_proj_us-central1_drop"].expires.Equal(dropEntry.expires)
	tr.mu.RUnlock()
	if !stillFullTTL {
		t.Error("forget with stale resolved timestamp shortened a refreshed entry")
	}

	tr.forget("gke_proj_us-central1_drop", dropEntry.rt, dropEntry.resolved)
	assertExpiryHeapInvariants(t, tr)

	tr.mu.RLock()
	topID := tr.expiry[0].clusterID
	tr.mu.RUnlock()
	if topID != "gke_proj_us-central1_drop" {
		t.Errorf("expiry heap root after forget = %q, want gke_proj_us-central1_drop", topID)
	}
	clock.advance(failureTTL)
	if resp, err := roundTrip(t, tr, "gke_proj_us-central1_other", "/api"); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("RoundTripCluster(other) = %v, %v", resp, err)
	}
	assertExpiryHeapInvariants(t, tr)
	tr.mu.RLock()
	_, keepActive := tr.clusters["gke_proj_us-central1_keep"]
	_, dropActive := tr.clusters["gke_proj_us-central1_drop"]
	tr.mu.RUnlock()
	if !keepActive || dropActive {
		t.Errorf("after failureTTL: keepActive=%v, dropActive=%v; want true, false", keepActive, dropActive)
	}
}

func TestTransportUserAgentValidationAndDiscoveryHeader(t *testing.T) {
	inClusterSrv := newFakeAPIServer(t, nil)
	inCluster := &rest.Config{
		Host:            inClusterSrv.URL,
		BearerToken:     testSAToken,
		TLSClientConfig: rest.TLSClientConfig{CAData: inClusterSrv.caPEM()},
	}

	if _, err := New(context.Background(), Config{InCluster: inCluster, UserAgent: "bad\r\nagent"}); err == nil {
		t.Fatal("New accepted an invalid Config.UserAgent")
	}

	gkeAPI := newFakeAPIServer(t, nil)
	var sawDiscoveryUA atomic.Value
	containerSrv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sawDiscoveryUA.Store(r.Header.Get("User-Agent"))
		desc := clusterDescription{Endpoint: strings.TrimPrefix(gkeAPI.URL, "https://")}
		desc.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(gkeAPI.caPEM())
		_ = json.NewEncoder(w).Encode(desc)
	}))
	t.Cleanup(containerSrv.Close)

	const wantUA = "test-proxy/1.2.3"
	tr, err := New(context.Background(), Config{
		InCluster:       inCluster,
		TokenSource:     oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
		ContainerAPIURL: containerSrv.URL,
		UserAgent:       wantUA,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	tr.discovery.Transport = &oauth2.Transport{
		Source: oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
		Base:   containerSrv.Client().Transport,
	}

	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, "http://proxy/api/v1/pods", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := tr.RoundTripCluster(context.Background(), testClusterID, req)
	if err != nil {
		t.Fatalf("RoundTripCluster: %v", err)
	}
	_ = resp.Body.Close()
	if got, _ := sawDiscoveryUA.Load().(string); got != wantUA {
		t.Errorf("Container API discovery User-Agent = %q, want %q", got, wantUA)
	}
}

// errInjectedDial is what failingDial fails with.
var errInjectedDial = errors.New("dial tcp 192.0.2.1:443: connect: connection refused")

func failingDial(context.Context, string, string) (net.Conn, error) {
	return nil, errInjectedDial
}

// dialUntilCanceled returns a dial that closes dialing once it has begun and then waits
// for its context or for the test to end.
func dialUntilCanceled(t *testing.T) (dial func(context.Context, string, string) (net.Conn, error), dialing <-chan struct{}) {
	t.Helper()
	began, stop := make(chan struct{}), make(chan struct{})
	t.Cleanup(func() { close(stop) })
	var once sync.Once
	return func(ctx context.Context, _, _ string) (net.Conn, error) {
		once.Do(func() { close(began) })
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-stop:
			return nil, errInjectedDial
		}
	}, began
}

func isConnectFailure(err error) bool {
	var connectErr *k8sapiproxy.UpstreamConnectError
	return errors.As(err, &connectErr)
}

// roundTripMarked sends a request the way a handler with Config.ConnectFailureTTL set does:
// on a context that asks for connect failures. upgrade makes it an exec's upgrade.
func roundTripMarked(t *testing.T, tr k8sapiproxy.UpstreamTransport, clusterID string, upgrade bool) (*http.Response, error) {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/api", nil)
	req.RequestURI = ""
	req.URL.Scheme, req.URL.Host, req.Host = "", "", ""
	if upgrade {
		req.Header.Set("Connection", "Upgrade")
		req.Header.Set("Upgrade", "SPDY/3.1")
	}
	resp, err := tr.RoundTripCluster(k8sapiproxy.WithConnectFailures(context.Background()), clusterID, req)
	if err == nil {
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
	}
	return resp, err
}

// roundTripCanceledOnce sends such a request and cancels it when dialing closes.
func roundTripCanceledOnce(t *testing.T, tr k8sapiproxy.UpstreamTransport, dialing <-chan struct{}) error {
	t.Helper()
	ctx, cancel := context.WithCancel(k8sapiproxy.WithConnectFailures(context.Background()))
	defer cancel()
	go func() {
		<-dialing
		cancel()
	}()
	req := httptest.NewRequest(http.MethodGet, "/api", nil)
	req.RequestURI = ""
	req.URL.Scheme, req.URL.Host, req.Host = "", "", ""
	resp, err := tr.RoundTripCluster(ctx, k8sapiproxy.InClusterID, req)
	if err == nil {
		_ = resp.Body.Close()
	}
	return err
}

// The handler counts each *k8sapiproxy.UpstreamConnectError towards answering a cluster's
// requests without the transport, so only a connection that could not be established may
// be one: never a response, a failed resolution, an upgrade's own dial, or a request its
// caller gave up on; and none at all for a request that did not ask. The failures are
// injected through the dialer, not met on a port that was just closed.
func TestRoundTripMarksOnlyConnectFailures(t *testing.T) {
	t.Run("failed dial", func(t *testing.T) {
		inCluster := newFakeAPIServer(t, nil)
		api := newFakeContainerAPI(t, http.StatusOK, nil)
		tr := newTestTransport(t, inCluster, nil, api, func(c *Config) { c.InCluster.Dial = failingDial })
		if _, err := roundTripMarked(t, tr, k8sapiproxy.InClusterID, false); !isConnectFailure(err) {
			t.Errorf("RoundTripCluster through a failing dialer = %v, want a connect failure", err)
		}
		// Two in a row, as the handler would need: an upgrade dials for itself every time,
		// so its failures say nothing about the connections reads are pooled on.
		for range 2 {
			if _, err := roundTripMarked(t, tr, k8sapiproxy.InClusterID, true); err == nil || isConnectFailure(err) {
				t.Errorf("an upgrade through a failing dialer = %v, want an error that is not a connect failure", err)
			}
		}
		if _, err := roundTrip(t, tr, k8sapiproxy.InClusterID, "/api"); err == nil || isConnectFailure(err) {
			t.Errorf("RoundTripCluster on a context that did not ask = %v, want the plain dial error", err)
		}
	})
	t.Run("failed TLS handshake", func(t *testing.T) {
		inCluster := newFakeAPIServer(t, nil)
		gke := newFakeAPIServer(t, nil)
		api := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
			d := ipEndpoint(gke)()
			d.MasterAuth.ClusterCACertificate = base64.StdEncoding.EncodeToString(selfSignedCAPEM(t))
			return d
		})
		tr := newTestTransport(t, inCluster, nil, api, nil)
		if _, err := roundTripMarked(t, tr, testClusterID, false); !isConnectFailure(err) {
			t.Errorf("RoundTripCluster against an untrusted certificate = %v, want a connect failure", err)
		}
	})
	t.Run("caller gone during the dial", func(t *testing.T) {
		inCluster := newFakeAPIServer(t, nil)
		api := newFakeContainerAPI(t, http.StatusOK, nil)
		dial, dialing := dialUntilCanceled(t)
		tr := newTestTransport(t, inCluster, nil, api, func(c *Config) { c.InCluster.Dial = dial })
		if err := roundTripCanceledOnce(t, tr, dialing); err == nil || isConnectFailure(err) {
			t.Errorf("RoundTripCluster canceled while dialling = %v, want an error that is not a connect failure", err)
		}
	})
	t.Run("response from the API server", func(t *testing.T) {
		inCluster := newFakeAPIServer(t, nil)
		var status atomic.Int32
		gke := newFakeAPIServer(t, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(int(status.Load())) })
		api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
		tr := newTestTransport(t, inCluster, nil, api, nil)
		for _, code := range []int{http.StatusUnauthorized, http.StatusForbidden, http.StatusInternalServerError, http.StatusServiceUnavailable} {
			status.Store(int32(code))
			if resp, err := roundTripMarked(t, tr, testClusterID, false); err != nil || resp.StatusCode != code {
				t.Errorf("RoundTripCluster = %v, %v; want the API server's %d and no error", resp, err, code)
			}
		}
	})
	t.Run("failed resolution", func(t *testing.T) {
		inCluster := newFakeAPIServer(t, nil)
		api := newFakeContainerAPI(t, http.StatusForbidden, nil)
		tr := newTestTransport(t, inCluster, nil, api, nil)
		if _, err := roundTripMarked(t, tr, testClusterID, false); err == nil || isConnectFailure(err) {
			t.Errorf("RoundTripCluster with a failing Container API = %v, want an error that is not a connect failure", err)
		}
	})
	t.Run("Container API that cannot be dialled", func(t *testing.T) {
		inCluster := newFakeAPIServer(t, nil)
		api := newFakeContainerAPI(t, http.StatusOK, nil)
		tr := newTestTransport(t, inCluster, nil, api, nil)
		tr.discovery.Transport.(*oauth2.Transport).Base = &http.Transport{DialContext: failingDial}
		if _, err := roundTripMarked(t, tr, testClusterID, false); err == nil || isConnectFailure(err) {
			t.Errorf("RoundTripCluster with an unreachable Container API = %v, want an error that is not a connect failure: the cluster was never dialled", err)
		}
	})
}

// Seeing a failed connection changes no transport: a cluster verified against its own CA
// and the in-cluster API server keep client-go's 10-second TLS handshake timeout, a DNS
// endpoint on the system roots stays on http.DefaultTransport, a static upstream keeps
// what it cloned from it, and none has a response-header timeout, which would cut off a
// slow list.
func TestTransportsKeepTheirConnectTimeouts(t *testing.T) {
	const wantTLSHandshakeTimeout = 10 * time.Second
	check := func(name string, base *http.Transport) {
		t.Helper()
		if base.TLSHandshakeTimeout != wantTLSHandshakeTimeout {
			t.Errorf("%s: TLSHandshakeTimeout = %v, want %v", name, base.TLSHandshakeTimeout, wantTLSHandshakeTimeout)
		}
		if base.ResponseHeaderTimeout != 0 {
			t.Errorf("%s: ResponseHeaderTimeout = %v, want none", name, base.ResponseHeaderTimeout)
		}
	}

	inCluster := newFakeAPIServer(t, nil)
	gke := newFakeAPIServer(t, nil)
	api := newFakeContainerAPI(t, http.StatusOK, ipEndpoint(gke))
	tr := newTestTransport(t, inCluster, nil, api, nil)
	entry, err := tr.cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("cluster: %v", err)
	}
	check("IP endpoint requests", baseTransport(t, entry.rt.rt))
	check("IP endpoint upgrades", baseTransport(t, entry.rt.upgrade))
	check("in-cluster requests", baseTransport(t, tr.inClusterRT.rt))
	check("in-cluster upgrades", baseTransport(t, tr.inClusterRT.upgrade))

	yes := true
	dnsAPI := newFakeContainerAPI(t, http.StatusOK, func() clusterDescription {
		var d clusterDescription
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = strings.TrimPrefix(gke.URL, "https://")
		d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
		return d
	})
	dnsEntry, err := newTestTransport(t, inCluster, nil, dnsAPI, nil).cluster(context.Background(), testClusterID)
	if err != nil {
		t.Fatalf("DNS endpoint cluster: %v", err)
	}
	if base := baseTransport(t, dnsEntry.rt.rt); http.RoundTripper(base) != http.DefaultTransport {
		t.Errorf("DNS endpoint requests go through %p, want http.DefaultTransport", base)
	}

	for _, url := range []string{"http://127.0.0.1:8080", "https://127.0.0.1:8443"} {
		st, err := NewStatic(StaticConfig{URL: url})
		if err != nil {
			t.Fatalf("NewStatic(%s): %v", url, err)
		}
		check(url+" requests", st.rt.(*http.Transport))
		check(url+" upgrades", st.upgrade.(*http.Transport))
	}
}

func TestDiscoverSendsFieldsProjectionAndAvoidsOversizeNodePools(t *testing.T) {
	gke := newFakeAPIServer(t, nil)
	inCluster := newFakeAPIServer(t, nil)
	var gotFields string
	api := &fakeContainerAPI{}
	api.Server = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		api.calls.Add(1)
		gotFields = r.URL.Query().Get("fields")
		if gotFields == "" {
			// Unprojected payload simulates a high node-pool cluster exceeding maxClusterResponse (4 MiB).
			padding := strings.Repeat("x", maxClusterResponse+1024)
			_, _ = w.Write([]byte(`{"endpoint":"10.0.0.1","nodePools":[{"name":"` + padding + `"}]}`))
			return
		}
		_ = json.NewEncoder(w).Encode(ipEndpoint(gke)())
	}))
	t.Cleanup(api.Close)

	tr := newTestTransport(t, inCluster, nil, api, nil)
	if _, err := tr.cluster(context.Background(), testClusterID); err != nil {
		t.Fatalf("discover failed with fields projection: %v", err)
	}
	wantFields := "endpoint,masterAuth/clusterCaCertificate,controlPlaneEndpointsConfig"
	if gotFields != wantFields {
		t.Errorf("Container API fields query = %q, want %q", gotFields, wantFields)
	}
}
