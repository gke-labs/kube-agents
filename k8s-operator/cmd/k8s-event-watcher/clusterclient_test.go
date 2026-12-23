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
	"sync"
	"testing"
	"time"

	authenticationv1 "k8s.io/api/authentication/v1"
	authorizationv1 "k8s.io/api/authorization/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sruntime "k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/cache"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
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

// TestBrokerReflectorRecoversFromExpiry verifies that a broker-routed
// reflector using the pooled cluster client syncs, recovers from a 410 watch
// expiry, and delivers subsequent events.
func TestBrokerReflectorRecoversFromExpiry(t *testing.T) {
	s := fakeapiserver.Start(fakeapiserver.Options{Seed: 5, Sizes: fakeapiserver.Sizes{Nodes: 7, Pods: 23, Events: 61}})
	t.Cleanup(s.Close)
	broker, ids := brokerFor(t, s)
	cfg, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	client, err := newClusterClient(cfg)
	if err != nil {
		t.Fatal(err)
	}
	s.ThrottleFirst(1, time.Second)
	lw := cache.ToListWatcherWithWatchListSemantics(&cache.ListWatch{
		ListWithContextFunc: func(ctx context.Context, opts metav1.ListOptions) (k8sruntime.Object, error) {
			return client.CoreV1().Events(metav1.NamespaceAll).List(ctx, opts)
		},
		WatchFuncWithContext: func(ctx context.Context, opts metav1.ListOptions) (watch.Interface, error) {
			return client.CoreV1().Events(metav1.NamespaceAll).Watch(ctx, opts)
		},
	}, client)
	store := cache.NewStore(cache.MetaNamespaceKeyFunc)
	reflector := cache.NewReflector(lw, &corev1.Event{}, store, 0)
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
		cfgA := &rest.Config{Host: "http://a.example", Transport: rt}
		cfgB := &rest.Config{Host: "http://b.example", Transport: rt}
		if canShareClusterHTTPClient(cfgA) || canShareClusterHTTPClient(cfgB) {
			t.Fatal("canShareClusterHTTPClient returned true for custom non-comparable Transport; want false")
		}
		c1, err := sharedClusterHTTPClient(cfgA)
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(1) error: %v", err)
		}
		c2, err := sharedClusterHTTPClient(cfgB)
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(2) error: %v", err)
		}
		if c1 == c2 {
			t.Fatalf("non-comparable custom Transport shared an *http.Client (%p); want isolated clients", c1)
		}
	})

	t.Run("CustomHTTPTransportPointerNotShared", func(t *testing.T) {
		customTr := http.DefaultTransport.(*http.Transport).Clone()
		cfgA := &rest.Config{Host: "http://a.example", Transport: customTr}
		cfgB := &rest.Config{Host: "http://b.example", Transport: customTr}
		if canShareClusterHTTPClient(cfgA) || canShareClusterHTTPClient(cfgB) {
			t.Fatal("canShareClusterHTTPClient returned true for custom *http.Transport; want false")
		}
		c1, err := sharedClusterHTTPClient(cfgA)
		if err != nil {
			t.Fatalf("sharedClusterHTTPClient(1) error: %v", err)
		}
		c2, err := sharedClusterHTTPClient(cfgB)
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

		cA, err := newClusterClient(&rest.Config{Host: srv.URL + "/a", BearerTokenFile: tokFileA})
		if err != nil {
			t.Fatalf("cluster A: %v", err)
		}
		cB, err := newClusterClient(&rest.Config{Host: srv.URL + "/b", BearerTokenFile: tokFileB})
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

	c1, err := newClusterClient(cfg1)
	if err != nil {
		t.Fatal(err)
	}
	c2, err := newClusterClient(cfg2)
	if err != nil {
		t.Fatal(err)
	}

	rc1 := c1.CoreV1().RESTClient().(*rest.RESTClient)
	rc2 := c2.CoreV1().RESTClient().(*rest.RESTClient)

	if rc1 == rc2 {
		t.Fatal("distinct clusters shared a *rest.RESTClient; only the underlying *http.Client should be shared")
	}
	if rc1.Client != rc2.Client {
		t.Fatalf("qualifying broker clients did not share *http.Client: %p vs %p", rc1.Client, rc2.Client)
	}
	if baseTransport(rc1.Client.Transport) != http.DefaultTransport {
		t.Fatal("qualifying broker client does not wrap http.DefaultTransport")
	}

	// Swapping http.DefaultTransport must produce a fresh client wrapping the
	// replacement transport.
	origDefault := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = origDefault })

	replacement := origDefault.(*http.Transport).Clone()
	http.DefaultTransport = replacement

	cfg3, err := broker.ClientConfig(ids[0])
	if err != nil {
		t.Fatal(err)
	}
	c3, err := newClusterClient(cfg3)
	if err != nil {
		t.Fatal(err)
	}
	rc3 := c3.CoreV1().RESTClient().(*rest.RESTClient)
	if rc3.Client == rc1.Client {
		t.Fatal("swapping http.DefaultTransport returned a stale cached *http.Client")
	}
	if baseTransport(rc3.Client.Transport) != replacement {
		t.Fatal("client after DefaultTransport swap does not wrap the new DefaultTransport")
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
				if _, err := newClusterClient(cfg); err != nil {
					t.Errorf("newClusterClient(%d,%d): %v", id, j, err)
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

	client, err := newClusterClient(&rest.Config{Host: srv.URL})
	if err != nil {
		t.Fatalf("newClusterClient: %v", err)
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

	// Verify AuthorizationV1 and AuthenticationV1 share the client's HTTP
	// client and RateLimiter so on-demand preflight clients do not bypass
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
	if _, err := newClusterClient(&rest.Config{Host: srv.URL, QPS: 5, Burst: 0}); err == nil {
		t.Fatal("newClusterClient(QPS=5, Burst=0) succeeded; want validation error")
	}
	if _, err := newClusterClient(&rest.Config{Host: srv.URL, Burst: -1}); err == nil {
		t.Fatal("newClusterClient(Burst=-1) succeeded; want validation error")
	}
	noLimitClient, err := newClusterClient(&rest.Config{Host: srv.URL, QPS: -1})
	if err != nil {
		t.Fatalf("newClusterClient(QPS=-1): %v", err)
	}
	if noLimitClient.CoreV1().RESTClient().(*rest.RESTClient).GetRateLimiter() != nil {
		t.Fatal("newClusterClient(QPS=-1) attached a RateLimiter; want nil")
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
