package upstream

import (
	"context"
	"net/http"
	"net/url"
	"reflect"
	"testing"

	"golang.org/x/oauth2"
	utilnet "k8s.io/apimachinery/pkg/util/net"
	"k8s.io/client-go/rest"
)

// The operator gives kube-proxy the install's outbound proxy as HTTPS_PROXY and
// its CA bundle as SSL_CERT_DIR (spec.proxy). Both reach a request only through
// net/http's defaults: a transport that keeps a proxy function, and a TLS
// config that names no roots of its own. These tests hold this package's two
// clients, the Container API's and a GKE cluster's, to those defaults, so a
// later edit that pins either one takes kube-proxy off the proxy with a failing
// test and not silently. kube-proxy's token and trace clients are built in
// other packages.

const (
	dnsEndpointCase = "DNS endpoint"
	// noProxyWithCIDR makes client-go wrap the environment's proxy function.
	noProxyWithCIDR = "192.0.2.0/24"
)

// baseTransport unwraps rt down to the *http.Transport that dials.
func baseTransport(t *testing.T, rt http.RoundTripper) *http.Transport {
	t.Helper()
	for range 16 {
		switch v := rt.(type) {
		case *http.Transport:
			return v
		case *oauth2.Transport:
			rt = v.Base
		case utilnet.RoundTripperWrapper:
			rt = v.WrappedRoundTripper()
		default:
			t.Fatalf("round tripper %T wraps nothing this test can follow", rt)
		}
	}
	t.Fatal("round tripper chain is deeper than this test follows")
	return nil
}

// environmentProxyFunctions returns the code pointers of the two proxy
// functions client-go gives a transport whose config names none: net/http's
// ProxyFromEnvironment, and client-go's wrapper around it for a NO_PROXY that
// holds a CIDR block. Which one a transport carries depends on the environment
// when it was built, and client-go caches transports across tests.
func environmentProxyFunctions(t *testing.T) (fromEnv, fromEnvWithCIDRs uintptr) {
	t.Helper()
	t.Setenv("NO_PROXY", noProxyWithCIDR)
	wrapped := utilnet.NewProxierWithNoProxyCIDR(http.ProxyFromEnvironment)
	return reflect.ValueOf(http.ProxyFromEnvironment).Pointer(), reflect.ValueOf(wrapped).Pointer()
}

func TestContainerAPIClientKeepsTheDefaultTransport(t *testing.T) {
	inCluster := newFakeAPIServer(t, nil)
	tr, err := New(context.Background(), Config{
		InCluster: &rest.Config{
			Host:            inCluster.URL,
			BearerToken:     testSAToken,
			TLSClientConfig: rest.TLSClientConfig{CAData: inCluster.caPEM()},
		},
		TokenSource: oauth2.StaticTokenSource(&oauth2.Token{AccessToken: testToken}),
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ot, ok := tr.discovery.Transport.(*oauth2.Transport)
	if !ok {
		t.Fatalf("discovery transport is %T, want *oauth2.Transport", tr.discovery.Transport)
	}
	// A nil base is http.DefaultTransport: the proxy from the environment and
	// the system roots, which SSL_CERT_DIR adds to.
	if ot.Base != nil {
		t.Errorf("the Container API client has its own base transport %T; it must stay on http.DefaultTransport to use HTTPS_PROXY and SSL_CERT_DIR", ot.Base)
	}
}

func TestGKEClusterTransportsKeepAProxyFunction(t *testing.T) {
	for name, desc := range map[string]func(*fakeAPIServer) func() clusterDescription{
		"IP endpoint": ipEndpoint,
		dnsEndpointCase: func(s *fakeAPIServer) func() clusterDescription {
			return func() clusterDescription {
				yes := true
				d := ipEndpoint(s)()
				d.ControlPlaneEndpointsConfig.DNSEndpointConfig.Endpoint = d.Endpoint
				d.ControlPlaneEndpointsConfig.DNSEndpointConfig.AllowExternalTraffic = &yes
				return d
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			inCluster := newFakeAPIServer(t, nil)
			gke := newFakeAPIServer(t, nil)
			api := newFakeContainerAPI(t, http.StatusOK, desc(gke))
			tr := newTestTransport(t, inCluster, nil, api, nil)

			entry, err := tr.cluster(context.Background(), testClusterID)
			if err != nil {
				t.Fatalf("cluster: %v", err)
			}
			fromEnv, fromEnvWithCIDRs := environmentProxyFunctions(t)
			for which, rt := range map[string]http.RoundTripper{"requests": entry.rt.rt, "upgrades": entry.rt.upgrade} {
				base := baseTransport(t, rt)
				if base.Proxy == nil {
					t.Fatalf("the transport for %s has no proxy function: kube-proxy would bypass HTTPS_PROXY", which)
				}
				if got := reflect.ValueOf(base.Proxy).Pointer(); got != fromEnv && got != fromEnvWithCIDRs {
					t.Errorf("the transport for %s has a proxy function of its own, not the environment's", which)
				}
				// The DNS endpoint is verified against the system roots, which
				// is what lets SSL_CERT_DIR add the proxy's CA.
				if name == dnsEndpointCase && base.TLSClientConfig != nil && base.TLSClientConfig.RootCAs != nil {
					t.Errorf("the DNS endpoint's transport for %s pins its own roots; SSL_CERT_DIR would not apply", which)
				}
				// The function must be callable for an outside host; what it
				// returns depends on this process's environment.
				if _, err := base.Proxy(&http.Request{URL: &url.URL{Scheme: "https", Host: "203.0.113.7:443"}}); err != nil {
					t.Errorf("the proxy function for %s failed: %v", which, err)
				}
			}
		})
	}
}
