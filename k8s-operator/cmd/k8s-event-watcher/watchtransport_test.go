package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	authenticationv1 "k8s.io/api/authentication/v1"
	authorizationv1 "k8s.io/api/authorization/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sruntime "k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/client-go/kubernetes/fake"
	"k8s.io/client-go/rest"
	k8stesting "k8s.io/client-go/testing"
	"k8s.io/client-go/tools/cache"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/testing/fakeapiserver"
)

// brokerFor stands in for the credential broker: one plain-HTTP server that
// serves each fake cluster under the path Broker.ClientConfig addresses it by,
// so the clients under test are built by the production code, transport and
// all. It returns the broker and the identities, in the order of servers.
func brokerFor(t *testing.T, servers ...*fakeapiserver.Server) (clusterprofiles.Broker, []clusterprofiles.Identity) {
	t.Helper()
	mux := http.NewServeMux()
	ids := make([]clusterprofiles.Identity, len(servers))
	for i, s := range servers {
		ids[i] = clusterprofiles.Identity{Project: "proj", Location: "us-central1", Cluster: fmt.Sprintf("cluster-%d", i)}
		prefix := fmt.Sprintf("/v1/k8s/%s/%s/%s", ids[i].Project, ids[i].Location, ids[i].Cluster)
		mux.Handle(prefix+"/", http.StripPrefix(prefix, s.Server.Config.Handler))
	}
	broker := httptest.NewServer(mux)
	t.Cleanup(broker.Close)
	token := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(token, []byte("test-token"), 0o600); err != nil {
		t.Fatal(err)
	}
	return clusterprofiles.Broker{URL: broker.URL, TokenFile: token}, ids
}

// The broker's config qualifies for the watch twin, and the twin differs from
// the shared transport in keep-alives and write buffer size alone. Fails if
// Broker.ClientConfig ever gains TLS, a dialer or a proxy, which would turn
// the twin off.
func TestBrokerConfigGetsANonPooledWatchTransport(t *testing.T) {
	broker, ids := brokerFor(t, fakeapiserver.Start(fakeapiserver.Options{Seed: 1, Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}}))
	cfg, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	twin, separate := watchConfig(cfg)
	if !separate {
		t.Fatal("the broker's config does not get a watch twin; a pooled watch can stall another cluster's relist (#4825)")
	}
	if cfg.Transport != nil {
		t.Fatal("watchConfig changed the original config's transport; lists must stay on the shared pool")
	}
	got, ok := twin.Transport.(*http.Transport)
	if !ok || !got.DisableKeepAlives {
		t.Fatalf("watch twin transport = %#v; want an *http.Transport with keep-alives off", twin.Transport)
	}
	if got.WriteBufferSize != watchTransportWriteBufferSize {
		t.Fatalf("watch twin WriteBufferSize = %d; want %d", got.WriteBufferSize, watchTransportWriteBufferSize)
	}
	want := http.DefaultTransport.(*http.Transport).Clone()
	want.DisableKeepAlives = true
	if reflect.ValueOf(got.Proxy).Pointer() != reflect.ValueOf(want.Proxy).Pointer() ||
		reflect.ValueOf(got.DialContext).IsNil() != reflect.ValueOf(want.DialContext).IsNil() ||
		got.TLSHandshakeTimeout != want.TLSHandshakeTimeout || got.IdleConnTimeout != want.IdleConnTimeout ||
		got.MaxIdleConns != want.MaxIdleConns || got.ExpectContinueTimeout != want.ExpectContinueTimeout ||
		got.ForceAttemptHTTP2 != want.ForceAttemptHTTP2 ||
		got.ReadBufferSize != want.ReadBufferSize ||
		got.DisableCompression != want.DisableCompression {
		t.Fatalf("watch twin transport differs from http.DefaultTransport beyond keep-alives and write buffer:\n got %+v\nwant %+v", got, want)
	}
	if twin.Host != cfg.Host || twin.BearerTokenFile != cfg.BearerTokenFile {
		t.Fatalf("watch twin addresses %q with %q; want the original's %q with %q", twin.Host, twin.BearerTokenFile, cfg.Host, cfg.BearerTokenFile)
	}
}

// A config client-go already builds its own transport for is left as it is.
func TestWatchConfigLeavesAConfigWithItsOwnTransportAlone(t *testing.T) {
	for name, cfg := range map[string]*rest.Config{
		"a CA":     {Host: "https://h", TLSClientConfig: rest.TLSClientConfig{CAData: []byte("ca")}},
		"insecure": {Host: "https://h", TLSClientConfig: rest.TLSClientConfig{Insecure: true}},
		"a proxy":  {Host: "http://h", Proxy: http.ProxyFromEnvironment},
		"a dialer": {Host: "http://h", Dial: func(context.Context, string, string) (net.Conn, error) {
			return nil, fmt.Errorf("no dialing")
		}},
		"a transport":         {Host: "http://h", Transport: &http.Transport{}},
		"a wrapped transport": {Host: "http://h", WrapTransport: func(rt http.RoundTripper) http.RoundTripper { return rt }},
	} {
		t.Run(name, func(t *testing.T) {
			got, separate := watchConfig(cfg)
			if separate || got != cfg {
				t.Fatalf("watchConfig(%s) = %v, %v; want the config itself and false", name, got, separate)
			}
		})
	}
}

// The watcher opens its Events watch with the watch client, and everything
// else (the list, the access review) with the client.
func TestWatcherWatchesWithTheWatchClient(t *testing.T) {
	broker, ids := brokerFor(t, fakeapiserver.Start(fakeapiserver.Options{Seed: 1, Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}}))
	cfg, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	client, watchClient, err := newClusterClients(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if client == watchClient {
		t.Fatal("a broker-routed cluster got one client for both; want a separate watch client")
	}
	w := newWatcher(client, nil, targetCluster{Name: "c", Client: client, WatchClient: watchClient})
	if w.watchClient != watchClient || w.client != client {
		t.Fatal("the watcher does not hold the watch client for its watch")
	}
	if newWatcher(client, nil, targetCluster{Name: "c", Client: client}).watchClient != client {
		t.Fatal("with no watch client, the watcher should watch with its client")
	}

	// And the Events watch the reflector opens goes through the watch client.
	listFake, watchFake := fake.NewClientset(), fake.NewClientset()
	listFake.PrependWatchReactor("events", func(k8stesting.Action) (bool, watch.Interface, error) {
		t.Error("the Events watch went through the list client")
		return true, watch.NewFake(), nil
	})
	var watched atomic.Int64
	watchFake.PrependWatchReactor("events", func(k8stesting.Action) (bool, watch.Interface, error) {
		watched.Add(1)
		return true, watch.NewFake(), nil
	})
	fw := newWatcher(listFake, nil, targetCluster{Name: "c", Client: listFake, WatchClient: watchFake})
	wi, err := fw.newListWatch().Watch(metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	wi.Stop()
	if watched.Load() != 1 {
		t.Fatalf("watch client saw %d Events watches; want 1", watched.Load())
	}
}

// eventsListerWatcher is the watcher's split: the list on one client, the
// watch on another, with watch-list semantics as the watcher has them.
func eventsListerWatcher(list clusterClient, watchWith coreV1Client) cache.ListerWatcher {
	return cache.ToListWatcherWithWatchListSemantics(&cache.ListWatch{
		ListWithContextFunc: func(ctx context.Context, opts metav1.ListOptions) (k8sruntime.Object, error) {
			return list.CoreV1().Events(metav1.NamespaceAll).List(ctx, opts)
		},
		WatchFuncWithContext: func(ctx context.Context, opts metav1.ListOptions) (watch.Interface, error) {
			return watchWith.CoreV1().Events(metav1.NamespaceAll).Watch(ctx, opts)
		},
	}, list)
}

// reflectorRecoversThroughBroker is the reflector-expiry scenario #4823
// traced the race in (fakeapiserver's TestReflector_SyncsAndRecoversFromExpiry),
// on the production route: the clients come from Broker.ClientConfig, and split
// chooses the watcher's own (newClusterClients, the watch on its non-pooled
// twin) or one pooled client for both, as the watcher was before #4825. The
// fake throttles the first request, the reflector syncs, the fake expires its
// watch with a 410, and the reflector must stream the state again within 20 s.
// Under -race on Go 1.27.0 or 1.27.1 (golang/go#81404) the pooled client fails
// that a few times in a hundred: the re-stream lands on the connection the
// stopped watch left a reader parked on, and hangs until the connection closes.
func reflectorRecoversThroughBroker(t *testing.T, split bool) {
	t.Helper()
	s := fakeapiserver.Start(fakeapiserver.Options{Seed: 5, Sizes: fakeapiserver.Sizes{Nodes: 7, Pods: 23, Events: 61}})
	t.Cleanup(s.Close)
	broker, ids := brokerFor(t, s)
	cfg, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	var client clusterClient
	var watchWith coreV1Client
	if split {
		client, watchWith, err = newClusterClients(cfg)
	} else {
		client, err = newClusterClient(cfg)
		watchWith = client
	}
	if err != nil {
		t.Fatal(err)
	}
	s.ThrottleFirst(1, time.Second)
	store := cache.NewStore(cache.MetaNamespaceKeyFunc)
	reflector := cache.NewReflector(eventsListerWatcher(client, watchWith), &corev1.Event{}, store, 0)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go reflector.RunWithContext(ctx)

	eventually(t, 20*time.Second, func() bool { return len(store.List()) == 61 }, "the reflector's initial sync")
	s.Expire()
	eventually(t, 20*time.Second, func() bool { return s.Counts().WatchLists == 2 }, "the reflector to stream the state again")
	s.AddEvent(corev1.Event{ObjectMeta: metav1.ObjectMeta{Name: "after-expiry", Namespace: "team-1"}})
	eventually(t, 20*time.Second, func() bool {
		_, ok, _ := store.GetByKey("team-1/after-expiry")
		return ok
	}, "the post-expiry Event to reach the store")
}

// With the watcher's clients, a cluster reached through the broker recovers
// from an expired watch. The race is rare per run; this is the scenario, run
// on every CI pass, and the pooled baseline below is the comparison.
func TestBrokerReflectorRecoversFromExpiry(t *testing.T) {
	reflectorRecoversThroughBroker(t, true)
}

// The baseline the fix is measured against: one pooled client for list and
// watch, as before #4825. Opt-in, because on Go 1.27.0 or 1.27.1 under -race it
// is expected to fail a few runs in a hundred, and that failure is the point.
// go.mod's toolchain line selects a Go with the fix, so the command names one
// without it:
//
//	GOTOOLCHAIN=go1.27.1 KUBE_AGENTS_REPRO_POOLED=1 go test -race -run TestBrokerReflectorPooledBaseline -count=200 ./cmd/k8s-event-watcher/
func TestBrokerReflectorPooledBaseline(t *testing.T) {
	if os.Getenv("KUBE_AGENTS_REPRO_POOLED") != "1" {
		t.Skip("set KUBE_AGENTS_REPRO_POOLED=1 to run the pooled baseline")
	}
	reflectorRecoversThroughBroker(t, false)
}

// Every broker-routed cluster's list client shares http.DefaultTransport, while
// every broker-routed cluster's watch shares one DisableKeepAlives=true clone
// distinct from http.DefaultTransport so TCP connections are never pooled or
// reused across watches or with lists.
func TestBrokerClustersShareOnePoolButNotTheirWatches(t *testing.T) {
	a := fakeapiserver.Start(fakeapiserver.Options{Seed: 1, Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}})
	b := fakeapiserver.Start(fakeapiserver.Options{Seed: 2, Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}})
	t.Cleanup(a.Close)
	t.Cleanup(b.Close)
	broker, ids := brokerFor(t, a, b)
	var lists, watches []http.RoundTripper
	for _, id := range ids {
		cfg, err := broker.ClientConfig(id)
		if err != nil {
			t.Fatal(err)
		}
		lt, err := rest.TransportFor(cfg)
		if err != nil {
			t.Fatal(err)
		}
		lists = append(lists, baseTransport(lt))
		twin, separate := watchConfig(cfg)
		if !separate {
			t.Fatal("no watch twin for a broker-routed cluster")
		}
		watches = append(watches, twin.Transport)
	}
	if lists[0] != http.DefaultTransport || lists[1] != http.DefaultTransport {
		t.Fatalf("the clusters' list transports are %T and %T; want both on http.DefaultTransport, the shared pool this guards against", lists[0], lists[1])
	}
	if watches[0] != watches[1] {
		t.Fatal("broker-routed clusters allocated separate watch transports; want one shared DisableKeepAlives=true transport")
	}
	if watches[0] == http.DefaultTransport {
		t.Fatal("the clusters' watches sit on http.DefaultTransport; want a separate non-pooled transport")
	}
	wt, ok := watches[0].(*http.Transport)
	if !ok || !wt.DisableKeepAlives {
		t.Fatalf("shared watch transport = %#v; want *http.Transport with DisableKeepAlives=true", watches[0])
	}

	// Prove on the wire that sharing the DisableKeepAlives=true *http.Transport
	// never pools or reuses TCP connections between watch requests.
	var mu sync.Mutex
	seenAddrs := map[string]int{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seenAddrs[r.RemoteAddr]++
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(srv.Close)

	hc := &http.Client{Transport: wt}
	const numWatchReqs = 4
	for range numWatchReqs {
		resp, err := hc.Get(srv.URL)
		if err != nil {
			t.Fatalf("watch GET: %v", err)
		}
		_ = resp.Body.Close()
	}
	mu.Lock()
	defer mu.Unlock()
	if len(seenAddrs) != numWatchReqs {
		t.Fatalf("shared DisableKeepAlives watch transport reused a TCP connection: %d unique client addrs across %d requests (%v)", len(seenAddrs), numWatchReqs, seenAddrs)
	}
}

// baseTransport unwraps client-go's round-tripper wrappers (bearer auth,
// user agent) to the transport underneath.
func baseTransport(rt http.RoundTripper) http.RoundTripper {
	for {
		w, ok := rt.(interface{ WrappedRoundTripper() http.RoundTripper })
		if !ok {
			return rt
		}
		rt = w.WrappedRoundTripper()
	}
}

// Discovery hands each broker-routed cluster a separate watch client, and a
// cluster reached directly over TLS keeps the one client it had.
func TestDiscoveryGivesBrokerClustersAWatchClient(t *testing.T) {
	for _, viaBroker := range []bool{true, false} {
		t.Run(fmt.Sprintf("viaBroker=%v", viaBroker), func(t *testing.T) {
			stubGKE(t)
			if viaBroker {
				token := filepath.Join(t.TempDir(), "token")
				if err := os.WriteFile(token, []byte("t"), 0o600); err != nil {
					t.Fatal(err)
				}
				discovery.Broker = &clusterprofiles.Broker{URL: "http://127.0.0.1:1", TokenFile: token}
			}
			dir := t.TempDir()
			writeClusterProfile(t, dir, "cluster-projA-prod-us-central1", "projA", "prod", "us-central1")
			clusters, err := discoverClusterProfiles(context.Background(), dir, newMetrics())
			if err != nil || len(clusters) != 1 {
				t.Fatalf("discoverClusterProfiles = %v, %v; want one cluster", clusterNames(clusters), err)
			}
			c := clusters[0]
			if viaBroker && (c.WatchClient == nil || c.WatchClient == c.Client) {
				t.Fatal("a broker-routed cluster has no separate watch client")
			}
			if viaBroker {
				// The client actually built must sit on the non-pooled twin, not
				// merely be a second client on the shared pool.
				rc, ok := c.WatchClient.CoreV1().RESTClient().(*rest.RESTClient)
				if !ok || rc.Client == nil {
					t.Fatalf("watch client's REST client is %T; want a *rest.RESTClient with an HTTP client", c.WatchClient.CoreV1().RESTClient())
				}
				if tr, ok := baseTransport(rc.Client.Transport).(*http.Transport); !ok || !tr.DisableKeepAlives {
					t.Fatalf("watch client's transport is %T (%v); want an *http.Transport with keep-alives off", baseTransport(rc.Client.Transport), ok)
				}
				lrc := c.Client.CoreV1().RESTClient().(*rest.RESTClient)
				if baseTransport(lrc.Client.Transport) != http.DefaultTransport {
					t.Fatal("the list client left the shared pool; lists should stay pooled")
				}
			}
			if !viaBroker && c.WatchClient != c.Client {
				t.Fatal("a directly reached TLS cluster got a second client; want its one client for the watch too")
			}
		})
	}
}

// nonComparableRoundTripper contains a func and slice field so using it as a
// map key in Go panics at runtime; sharedClusterHTTPClient must reject it
// without panicking and without sharing.
type nonComparableRoundTripper struct {
	fn   func(*http.Request) (*http.Response, error)
	tags []string
}

func (rt nonComparableRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	return rt.fn(req)
}

type noopAuthConfigPersister struct{}

func (noopAuthConfigPersister) Persist(map[string]string) error { return nil }

func generateSelfSignedCertPEM(t *testing.T, cn string) (certPEM, keyPEM []byte) {
	t.Helper()
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate key: %v", err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: cn},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(time.Hour),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageDigitalSignature,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &priv.PublicKey, priv)
	if err != nil {
		t.Fatalf("create certificate: %v", err)
	}
	keyDER, err := x509.MarshalECPrivateKey(priv)
	if err != nil {
		t.Fatalf("marshal private key: %v", err)
	}
	certPEM = pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM = pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER})
	return certPEM, keyPEM
}

func TestSharedClusterHTTPClientIsolation(t *testing.T) {
	if canShareClusterHTTPClient(nil) {
		t.Fatal("canShareClusterHTTPClient(nil) = true; want false")
	}

	caA, keyA := generateSelfSignedCertPEM(t, "cluster-a")
	caB, keyB := generateSelfSignedCertPEM(t, "cluster-b")
	dir := t.TempDir()
	caFileA := filepath.Join(dir, "ca-a.pem")
	caFileB := filepath.Join(dir, "ca-b.pem")
	certFileA := filepath.Join(dir, "cert-a.pem")
	keyFileA := filepath.Join(dir, "key-a.pem")
	certFileB := filepath.Join(dir, "cert-b.pem")
	keyFileB := filepath.Join(dir, "key-b.pem")
	tokFileA := filepath.Join(dir, "token-a")
	tokFileB := filepath.Join(dir, "token-b")
	for path, data := range map[string][]byte{
		caFileA:   caA,
		caFileB:   caB,
		certFileA: caA,
		keyFileA:  keyA,
		certFileB: caB,
		keyFileB:  keyB,
		tokFileA:  []byte("token-a"),
		tokFileB:  []byte("token-b"),
	} {
		if err := os.WriteFile(path, data, 0o600); err != nil {
			t.Fatalf("write %s: %v", path, err)
		}
	}

	nonShareableCases := []struct {
		name string
		a, b *rest.Config
	}{
		{
			name: "CAData",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{CAData: caA}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{CAData: caB}},
		},
		{
			name: "CAFile",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{CAFile: caFileA}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{CAFile: caFileB}},
		},
		{
			name: "CertData_KeyData",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{CertData: caA, KeyData: keyA}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{CertData: caB, KeyData: keyB}},
		},
		{
			name: "CertFile_KeyFile",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{CertFile: certFileA, KeyFile: keyFileA}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{CertFile: certFileB, KeyFile: keyFileB}},
		},
		{
			name: "Insecure",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{Insecure: true}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{Insecure: true}},
		},
		{
			name: "ServerName",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{ServerName: "a.internal"}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{ServerName: "b.internal"}},
		},
		{
			name: "NextProtos",
			a:    &rest.Config{Host: "https://a.example", TLSClientConfig: rest.TLSClientConfig{NextProtos: []string{"http/1.1"}}},
			b:    &rest.Config{Host: "https://b.example", TLSClientConfig: rest.TLSClientConfig{NextProtos: []string{"http/1.1"}}},
		},
		{
			name: "DisableCompression",
			a:    &rest.Config{Host: "http://a.example", DisableCompression: true, Timeout: time.Second},
			b:    &rest.Config{Host: "http://b.example", DisableCompression: true, Timeout: time.Second},
		},
		{
			name: "BearerToken",
			a:    &rest.Config{Host: "http://a.example", BearerToken: "tok-a"},
			b:    &rest.Config{Host: "http://b.example", BearerToken: "tok-b"},
		},
		{
			name: "Username_Password",
			a:    &rest.Config{Host: "http://a.example", Username: "alice", Password: "pw1"},
			b:    &rest.Config{Host: "http://b.example", Username: "bob", Password: "pw2"},
		},
		{
			name: "Impersonate_UserName",
			a:    &rest.Config{Host: "http://a.example", Impersonate: rest.ImpersonationConfig{UserName: "u1"}},
			b:    &rest.Config{Host: "http://b.example", Impersonate: rest.ImpersonationConfig{UserName: "u2"}},
		},
		{
			name: "Impersonate_UID",
			a:    &rest.Config{Host: "http://a.example", Impersonate: rest.ImpersonationConfig{UID: "uid-1"}},
			b:    &rest.Config{Host: "http://b.example", Impersonate: rest.ImpersonationConfig{UID: "uid-2"}},
		},
		{
			name: "Impersonate_Groups",
			a:    &rest.Config{Host: "http://a.example", Impersonate: rest.ImpersonationConfig{Groups: []string{"g1"}}},
			b:    &rest.Config{Host: "http://b.example", Impersonate: rest.ImpersonationConfig{Groups: []string{"g2"}}},
		},
		{
			name: "Impersonate_Extra",
			a:    &rest.Config{Host: "http://a.example", Impersonate: rest.ImpersonationConfig{Extra: map[string][]string{"k": {"v1"}}}},
			b:    &rest.Config{Host: "http://b.example", Impersonate: rest.ImpersonationConfig{Extra: map[string][]string{"k": {"v2"}}}},
		},
		{
			name: "ExecProvider",
			a: &rest.Config{
				Host: "http://a.example",
				ExecProvider: &clientcmdapi.ExecConfig{
					Command:            "/bin/true",
					APIVersion:         "client.authentication.k8s.io/v1beta1",
					InteractiveMode:    clientcmdapi.NeverExecInteractiveMode,
					ProvideClusterInfo: false,
				},
			},
			b: &rest.Config{
				Host: "http://b.example",
				ExecProvider: &clientcmdapi.ExecConfig{
					Command:            "/bin/true",
					APIVersion:         "client.authentication.k8s.io/v1beta1",
					InteractiveMode:    clientcmdapi.NeverExecInteractiveMode,
					ProvideClusterInfo: false,
				},
			},
		},
		{
			name: "Proxy",
			a:    &rest.Config{Host: "http://a.example", Proxy: http.ProxyFromEnvironment},
			b:    &rest.Config{Host: "http://b.example", Proxy: http.ProxyFromEnvironment},
		},
		{
			name: "Dial",
			a: &rest.Config{Host: "http://a.example", Dial: func(context.Context, string, string) (net.Conn, error) {
				return nil, fmt.Errorf("dial a")
			}},
			b: &rest.Config{Host: "http://b.example", Dial: func(context.Context, string, string) (net.Conn, error) {
				return nil, fmt.Errorf("dial b")
			}},
		},
		{
			name: "WrapTransport",
			a:    &rest.Config{Host: "http://a.example", WrapTransport: func(rt http.RoundTripper) http.RoundTripper { return rt }, Timeout: time.Second},
			b:    &rest.Config{Host: "http://b.example", WrapTransport: func(rt http.RoundTripper) http.RoundTripper { return rt }, Timeout: time.Second},
		},
	}

	for _, tc := range nonShareableCases {
		t.Run(tc.name, func(t *testing.T) {
			if canShareClusterHTTPClient(tc.a) || canShareClusterHTTPClient(tc.b) {
				t.Fatalf("canShareClusterHTTPClient returned true for %s; want false", tc.name)
			}
			c1, err := sharedClusterHTTPClient(tc.a)
			if err != nil {
				t.Fatalf("sharedClusterHTTPClient(a) error: %v", err)
			}
			c2, err := sharedClusterHTTPClient(tc.b)
			if err != nil {
				t.Fatalf("sharedClusterHTTPClient(b) error: %v", err)
			}
			if c1 == c2 {
				t.Fatalf("%s configs shared an *http.Client (%p); want isolated clients", tc.name, c1)
			}
		})
	}

	t.Run("AuthProvider_and_AuthConfigPersister", func(t *testing.T) {
		if canShareClusterHTTPClient(&rest.Config{
			Host:         "http://a.example",
			AuthProvider: &clientcmdapi.AuthProviderConfig{Name: "oidc"},
		}) {
			t.Fatal("canShareClusterHTTPClient returned true with AuthProvider set")
		}
		if canShareClusterHTTPClient(&rest.Config{
			Host:                "http://a.example",
			AuthConfigPersister: noopAuthConfigPersister{},
		}) {
			t.Fatal("canShareClusterHTTPClient returned true with AuthConfigPersister set")
		}
	})

	t.Run("NonComparableCustomTransport", func(t *testing.T) {
		rt := nonComparableRoundTripper{
			fn:   func(*http.Request) (*http.Response, error) { return nil, nil },
			tags: []string{"custom"},
		}
		c1, err := sharedClusterHTTPClient(&rest.Config{Host: "http://a.example", Transport: rt})
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(1) error: %v", err)
		}
		c2, err := sharedClusterHTTPClient(&rest.Config{Host: "http://b.example", Transport: rt})
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(2) error: %v", err)
		}
		if c1 == c2 {
			t.Fatalf("non-comparable custom Transport shared an *http.Client (%p); want isolated clients", c1)
		}
	})

	t.Run("CustomHTTPTransportPointerNotShared", func(t *testing.T) {
		customTr := http.DefaultTransport.(*http.Transport).Clone()
		c1, err := sharedClusterHTTPClient(&rest.Config{Host: "http://a.example", Transport: customTr})
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(1) error: %v", err)
		}
		c2, err := sharedClusterHTTPClient(&rest.Config{Host: "http://b.example", Transport: customTr})
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(2) error: %v", err)
		}
		if c1 == c2 {
			t.Fatalf("custom *http.Transport shared an *http.Client (%p); want isolated clients", c1)
		}
	})

	t.Run("DistinctBearerTokenFile_UserAgent_Timeout", func(t *testing.T) {
		cTokA, err := sharedClusterHTTPClient(&rest.Config{Host: "http://a.example", BearerTokenFile: tokFileA})
		if err != nil {
			t.Fatalf("tokFileA: %v", err)
		}
		cTokB, err := sharedClusterHTTPClient(&rest.Config{Host: "http://b.example", BearerTokenFile: tokFileB})
		if err != nil {
			t.Fatalf("tokFileB: %v", err)
		}
		if cTokA == cTokB {
			t.Fatal("distinct BearerTokenFile configs shared an *http.Client")
		}

		cUAA, err := sharedClusterHTTPClient(&rest.Config{Host: "http://a.example", BearerTokenFile: tokFileA, UserAgent: "ua-a"})
		if err != nil {
			t.Fatalf("ua-a: %v", err)
		}
		cUAB, err := sharedClusterHTTPClient(&rest.Config{Host: "http://b.example", BearerTokenFile: tokFileA, UserAgent: "ua-b"})
		if err != nil {
			t.Fatalf("ua-b: %v", err)
		}
		if cUAA == cUAB {
			t.Fatal("distinct UserAgent configs shared an *http.Client")
		}

		cTimeA, err := sharedClusterHTTPClient(&rest.Config{Host: "http://a.example", BearerTokenFile: tokFileA, Timeout: 5 * time.Second})
		if err != nil {
			t.Fatalf("timeout-a: %v", err)
		}
		cTimeB, err := sharedClusterHTTPClient(&rest.Config{Host: "http://b.example", BearerTokenFile: tokFileA, Timeout: 10 * time.Second})
		if err != nil {
			t.Fatalf("timeout-b: %v", err)
		}
		if cTimeA == cTimeB {
			t.Fatal("distinct Timeout configs shared an *http.Client")
		}
	})

	t.Run("DistinctBearerTokenFilesSendDistinctAuthHeaders", func(t *testing.T) {
		var mu sync.Mutex
		authByPath := map[string]string{}
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			authByPath[r.URL.Path] = r.Header.Get("Authorization")
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(emptyEventListJSON))
		}))
		t.Cleanup(srv.Close)

		cA, _, err := newClusterClients(&rest.Config{Host: srv.URL + "/a", BearerTokenFile: tokFileA})
		if err != nil {
			t.Fatalf("cluster A: %v", err)
		}
		cB, _, err := newClusterClients(&rest.Config{Host: srv.URL + "/b", BearerTokenFile: tokFileB})
		if err != nil {
			t.Fatalf("cluster B: %v", err)
		}
		if _, err := cA.CoreV1().Events("").List(context.Background(), metav1.ListOptions{}); err != nil {
			t.Fatalf("list A: %v", err)
		}
		if _, err := cB.CoreV1().Events("").List(context.Background(), metav1.ListOptions{}); err != nil {
			t.Fatalf("list B: %v", err)
		}
		mu.Lock()
		defer mu.Unlock()
		if authByPath["/a/api/v1/events"] != "Bearer token-a" || authByPath["/b/api/v1/events"] != "Bearer token-b" {
			t.Fatalf("authByPath = %v; want distinct tokens per cluster", authByPath)
		}
	})

	t.Run("MissingTokenFileErrorNotCachedAndRecovers", func(t *testing.T) {
		missingToken := filepath.Join(t.TempDir(), "projected-token")
		cfg := &rest.Config{Host: "http://a.example", BearerTokenFile: missingToken}
		if !canShareClusterHTTPClient(cfg) {
			t.Fatal("expected config with BearerTokenFile to qualify for sharing")
		}
		if c, err := sharedClusterHTTPClient(cfg); err == nil || c != nil {
			t.Fatalf("sharedClusterHTTPClient(missing token) = (%v, %v); want (nil, error)", c, err)
		}
		// Writing the token file later (e.g. before a subsequent profile rescan)
		// must succeed and build a real authenticated client rather than hitting
		// a poisoned nil cache entry.
		if err := os.WriteFile(missingToken, []byte("recovered-token"), 0o600); err != nil {
			t.Fatal(err)
		}
		c, err := sharedClusterHTTPClient(cfg)
		if err != nil || c == nil {
			t.Fatalf("sharedClusterHTTPClient after token creation = (%v, %v); want non-nil client", c, err)
		}
	})
}

func TestSharedClusterHTTPClientSharingAndDefaultTransportSwap(t *testing.T) {
	s1 := fakeapiserver.Start(fakeapiserver.Options{Seed: 1, Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}})
	s2 := fakeapiserver.Start(fakeapiserver.Options{Seed: 2, Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}})
	t.Cleanup(s1.Close)
	t.Cleanup(s2.Close)
	broker, ids := brokerFor(t, s1, s2)

	cfg1, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	cfg2, err := broker.ClientConfig(ids[1])
	if err != nil {
		t.Fatal(err)
	}

	c1, w1, err := newClusterClients(cfg1)
	if err != nil {
		t.Fatal(err)
	}
	c2, w2, err := newClusterClients(cfg2)
	if err != nil {
		t.Fatal(err)
	}

	rc1 := c1.CoreV1().RESTClient().(*rest.RESTClient)
	rc2 := c2.CoreV1().RESTClient().(*rest.RESTClient)
	wrc1 := w1.CoreV1().RESTClient().(*rest.RESTClient)
	wrc2 := w2.CoreV1().RESTClient().(*rest.RESTClient)

	if rc1 == rc2 || wrc1 == wrc2 {
		t.Fatal("distinct clusters shared a *rest.RESTClient; only the underlying *http.Client should be shared")
	}
	if rc1.Client != rc2.Client {
		t.Fatalf("qualifying broker list clients did not share *http.Client: %p vs %p", rc1.Client, rc2.Client)
	}
	if wrc1.Client != wrc2.Client {
		t.Fatalf("qualifying broker watch clients did not share *http.Client: %p vs %p", wrc1.Client, wrc2.Client)
	}
	if rc1.Client == wrc1.Client {
		t.Fatal("list and watch clients shared the same *http.Client; watch must use the non-pooled watch transport")
	}
	if baseTransport(wrc1.Client.Transport) != baseTransport(wrc2.Client.Transport) {
		t.Fatal("qualifying broker watch clients did not share the shared watch *http.Transport")
	}
	if rc1.GetRateLimiter() == wrc1.GetRateLimiter() {
		t.Fatal("list and watch clients shared one RateLimiter; watch must keep its own limiter")
	}

	// Swapping http.DefaultTransport must produce fresh list and watch clients
	// and a fresh shared watch transport cloned from the replacement transport.
	origDefault := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = origDefault })

	replacement := origDefault.(*http.Transport).Clone()
	http.DefaultTransport = replacement

	cfg3, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	c3, w3, err := newClusterClients(cfg3)
	if err != nil {
		t.Fatal(err)
	}
	rc3 := c3.CoreV1().RESTClient().(*rest.RESTClient)
	wrc3 := w3.CoreV1().RESTClient().(*rest.RESTClient)
	if rc3.Client == rc1.Client {
		t.Fatal("swapping http.DefaultTransport returned a stale cached list *http.Client")
	}
	if baseTransport(rc3.Client.Transport) != replacement {
		t.Fatal("list client after DefaultTransport swap does not wrap the new DefaultTransport")
	}
	if wrc3.Client == wrc1.Client {
		t.Fatal("swapping http.DefaultTransport returned a stale cached watch *http.Client")
	}
	if baseTransport(wrc3.Client.Transport) == baseTransport(wrc1.Client.Transport) {
		t.Fatal("swapping http.DefaultTransport reused the stale sharedWatchTransport")
	}

	// Restoring http.DefaultTransport back to origDefault (an A -> B -> A swap)
	// rebuilds sharedWatchTransport and must return a watch client wrapping the
	// current sharedWatchTransport rather than the pre-swap clone from wrc1.
	http.DefaultTransport = origDefault
	cfgRestored, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	_, wRestored, err := newClusterClients(cfgRestored)
	if err != nil {
		t.Fatal(err)
	}
	wrcRestored := wRestored.CoreV1().RESTClient().(*rest.RESTClient)
	wantTwin, _ := watchConfig(cfgRestored)
	if baseTransport(wrcRestored.Client.Transport) != wantTwin.Transport {
		t.Fatal("A -> B -> A DefaultTransport swap returned a watch client wrapping a stale pre-swap transport clone")
	}
	if wrcRestored.Client == wrc1.Client {
		t.Fatal("A -> B -> A DefaultTransport swap reused the pre-swap watch *http.Client")
	}

	// Swapping http.DefaultTransport to a non-*http.Transport RoundTripper must
	// bypass the cache safely and build a fresh client without panicking.
	customRT := nonComparableRoundTripper{
		fn:   func(*http.Request) (*http.Response, error) { return nil, nil },
		tags: []string{"default-swap"},
	}
	http.DefaultTransport = customRT
	c4, err := sharedClusterHTTPClient(&rest.Config{Host: cfg1.Host, BearerTokenFile: cfg1.BearerTokenFile})
	if err != nil {
		t.Fatalf("sharedClusterHTTPClient with non-*http.Transport DefaultTransport: %v", err)
	}
	c5, err := sharedClusterHTTPClient(&rest.Config{Host: cfg1.Host, BearerTokenFile: cfg1.BearerTokenFile})
	if err != nil {
		t.Fatalf("second sharedClusterHTTPClient with non-*http.Transport DefaultTransport: %v", err)
	}
	if c4 == c5 || c4 == rc1.Client || c4 == rc3.Client {
		t.Fatal("non-*http.Transport DefaultTransport returned a cached *http.Client")
	}
}

func TestSharedClusterHTTPClientBoundedCacheAndConcurrency(t *testing.T) {
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte("tok"), 0o600); err != nil {
		t.Fatal(err)
	}

	sharedHTTPClientsMu.Lock()
	clear(sharedHTTPClients)
	sharedHTTPClientsMu.Unlock()

	for i := range maxSharedHTTPClients + 10 {
		cfg := &rest.Config{
			Host:            "http://127.0.0.1:1",
			BearerTokenFile: tokenFile,
			Timeout:         time.Duration(i+1) * time.Millisecond,
		}
		if _, err := sharedClusterHTTPClient(cfg); err != nil {
			t.Fatalf("iter %d: %v", i, err)
		}
		sharedHTTPClientsMu.Lock()
		n := len(sharedHTTPClients)
		sharedHTTPClientsMu.Unlock()
		if n > maxSharedHTTPClients {
			t.Fatalf("sharedHTTPClients len = %d; exceeds cap %d", n, maxSharedHTTPClients)
		}
	}

	var wg sync.WaitGroup
	for g := range 8 {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for j := range 20 {
				cfg := &rest.Config{
					Host:            fmt.Sprintf("http://127.0.0.1:1/v1/k8s/p/l/c-%d-%d", id, j),
					BearerTokenFile: tokenFile,
				}
				if _, _, err := newClusterClients(cfg); err != nil {
					t.Errorf("newClusterClients(%d,%d): %v", id, j, err)
				}
			}
		}(g)
	}
	wg.Wait()
}

func TestMinimalKubeClientServesRequiredAPIGroups(t *testing.T) {
	var mu sync.Mutex
	seenPaths := map[string]string{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seenPaths[r.URL.Path] = r.Header.Get("User-Agent")
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/v1/events":
			_, _ = w.Write([]byte(emptyEventListJSON))
		case "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews":
			_, _ = w.Write([]byte(`{"kind":"SelfSubjectAccessReview","apiVersion":"authorization.k8s.io/v1","status":{"allowed":true}}`))
		case "/apis/authentication.k8s.io/v1/selfsubjectreviews":
			_, _ = w.Write([]byte(`{"kind":"SelfSubjectReview","apiVersion":"authentication.k8s.io/v1","status":{"userInfo":{"username":"system:serviceaccount:ns:watcher"}}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(srv.Close)

	client, watchClient, err := newClusterClients(&rest.Config{Host: srv.URL})
	if err != nil {
		t.Fatalf("newClusterClients: %v", err)
	}

	evList, err := client.CoreV1().Events(metav1.NamespaceAll).List(context.Background(), metav1.ListOptions{})
	if err != nil || evList.ResourceVersion != "1" {
		t.Fatalf("CoreV1().Events().List() = (%+v, %v); want ResourceVersion=1", evList, err)
	}
	ssar, err := client.AuthorizationV1().SelfSubjectAccessReviews().Create(context.Background(), &authorizationv1.SelfSubjectAccessReview{
		Spec: authorizationv1.SelfSubjectAccessReviewSpec{
			ResourceAttributes: &authorizationv1.ResourceAttributes{Verb: "watch", Resource: "events"},
		},
	}, metav1.CreateOptions{})
	if err != nil || !ssar.Status.Allowed {
		t.Fatalf("AuthorizationV1().SelfSubjectAccessReviews().Create() = (%+v, %v); want Allowed=true", ssar, err)
	}
	ssr, err := client.AuthenticationV1().SelfSubjectReviews().Create(context.Background(), &authenticationv1.SelfSubjectReview{}, metav1.CreateOptions{})
	if err != nil || ssr.Status.UserInfo.Username != "system:serviceaccount:ns:watcher" {
		t.Fatalf("AuthenticationV1().SelfSubjectReviews().Create() = (%+v, %v); want expected username", ssr, err)
	}

	// Verify AuthorizationV1 and AuthenticationV1 share the list client's HTTP
	// client and RateLimiter so on-demand preflight clients do not bypass list
	// rate limiting or allocate extra transports.
	coreRC := client.CoreV1().RESTClient().(*rest.RESTClient)
	authzRC := client.AuthorizationV1().RESTClient().(*rest.RESTClient)
	authnRC := client.AuthenticationV1().RESTClient().(*rest.RESTClient)
	if authzRC.Client != coreRC.Client || authnRC.Client != coreRC.Client {
		t.Fatal("on-demand AuthorizationV1/AuthenticationV1 clients did not reuse minimalKubeClient's *http.Client")
	}
	if authzRC.GetRateLimiter() != coreRC.GetRateLimiter() || authnRC.GetRateLimiter() != coreRC.GetRateLimiter() {
		t.Fatal("on-demand AuthorizationV1/AuthenticationV1 clients did not share minimalKubeClient's RateLimiter")
	}

	// Verify RateLimiter validation parity with kubernetes.NewForConfig:
	// positive QPS with non-positive Burst and negative Burst fail at
	// construction, while negative QPS disables client-side rate limiting.
	if _, _, err := newClusterClients(&rest.Config{Host: srv.URL, QPS: 5, Burst: 0}); err == nil {
		t.Fatal("newClusterClients(QPS=5, Burst=0) succeeded; want validation error")
	}
	if _, _, err := newClusterClients(&rest.Config{Host: srv.URL, Burst: -1}); err == nil {
		t.Fatal("newClusterClients(Burst=-1) succeeded; want validation error")
	}
	noLimitClient, _, err := newClusterClients(&rest.Config{Host: srv.URL, QPS: -1})
	if err != nil {
		t.Fatalf("newClusterClients(QPS=-1): %v", err)
	}
	if noLimitClient.CoreV1().RESTClient().(*rest.RESTClient).GetRateLimiter() != nil {
		t.Fatal("newClusterClients(QPS=-1) attached a RateLimiter; want nil")
	}

	// Verify watchClient also serves CoreV1.
	watchEvList, err := watchClient.CoreV1().Events(metav1.NamespaceAll).List(context.Background(), metav1.ListOptions{})
	if err != nil || watchEvList.ResourceVersion != "1" {
		t.Fatalf("watchClient.CoreV1().Events().List() = (%+v, %v); want ResourceVersion=1", watchEvList, err)
	}

	// Verify default Kubernetes User-Agent header was sent on every API group.
	wantUA := rest.DefaultKubernetesUserAgent()
	mu.Lock()
	defer mu.Unlock()
	for _, p := range []string{
		"/api/v1/events",
		"/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
		"/apis/authentication.k8s.io/v1/selfsubjectreviews",
	} {
		if got := seenPaths[p]; got != wantUA {
			t.Errorf("%s User-Agent = %q; want %q", p, got, wantUA)
		}
	}
}
