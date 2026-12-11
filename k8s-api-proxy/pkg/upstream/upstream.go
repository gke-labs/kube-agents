// Package upstream implements k8sapiproxy.UpstreamTransport: Transport (New) reaches the
// in-cluster API server and GKE clusters with Google credentials, while StaticTransport
// (NewStatic) forwards to one pre-resolved HTTP or HTTPS endpoint without cloud discovery.
package upstream

import (
	"bytes"
	"container/heap"
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"golang.org/x/net/http/httpguts"
	"golang.org/x/oauth2"
	"golang.org/x/oauth2/google"
	"golang.org/x/sync/singleflight"
	utilnet "k8s.io/apimachinery/pkg/util/net"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	defaultContainerAPIURL = "https://container.googleapis.com"
	cloudPlatformScope     = "https://www.googleapis.com/auth/cloud-platform"
	defaultEndpointTTL     = 10 * time.Minute
	// failureTTL bounds how often a cluster that cannot be resolved costs a Container API call.
	failureTTL          = 10 * time.Second
	discoveryTimeout    = 15 * time.Second
	kindClusterPrefix   = "kind-"
	httpsScheme         = "https"
	schemeSeparator     = "://"
	authorizationHeader = "Authorization"
	userAgentHeader     = "User-Agent"
	connectionHeader    = "Connection"
	upgradeToken        = "upgrade"
	http1Proto          = "http/1.1"
	// adcNotFound opens the error of a gke_ request made without Config.TokenSource
	// where no Application Default Credentials are found.
	adcNotFound = "Google Application Default Credentials are needed for a gke_ cluster and were not found"
	// maxRetiredTransports bounds how many expired active cluster transports are kept for reuse
	// across concurrent EndpointTTL refresh waves.
	maxRetiredTransports = 4096
	// maxTransportWrapDepth caps RoundTripper unwrapping when locating the underlying idle closer.
	maxTransportWrapDepth = 16
)

// Config configures a Transport.
type Config struct {
	// InCluster reaches the cluster the proxy runs in. Nil reads rest.InClusterConfig, which
	// rereads the pod's service-account token as the kubelet rotates it.
	InCluster *rest.Config
	// HostClusterID is the gke_ ID of the cluster the proxy runs in, if it has one; requests
	// for it go through InCluster rather than its public endpoint.
	HostClusterID string
	// TokenSource authenticates to the Container API and to GKE control planes. Nil uses
	// Application Default Credentials: on GKE, the Workload Identity the proxy's service
	// account maps to. They are looked up when a gke_ cluster is first requested, so a
	// Transport that only serves the cluster it runs in needs no Google credentials.
	TokenSource oauth2.TokenSource
	// ContainerAPIURL is the Container API base URL; empty is container.googleapis.com.
	ContainerAPIURL string
	// EndpointTTL is how long a resolved GKE endpoint is reused; zero is ten minutes.
	EndpointTTL time.Duration
	// UserAgent, when non-empty, is sent as the User-Agent header on GKE Container API
	// cluster discovery requests. Empty leaves net/http's default User-Agent in place.
	UserAgent string
}

// Transport forwards requests to the cluster a request's cluster ID names.
type Transport struct {
	hostClusterID   string
	inClusterTarget *url.URL
	inClusterRT     *roundTrippers
	tokens          oauth2.TokenSource
	discovery       *http.Client
	containerAPIURL string
	userAgent       string
	endpointTTL     time.Duration
	maxRetired      int
	// dnsCAData, when set, replaces the system roots for a DNS endpoint. Tests only.
	dnsCAData []byte
	now       func() time.Time

	mu            sync.RWMutex
	clusters      map[string]clusterEntry
	retired       map[string]retiredEntry
	expiry        expiryHeap
	retiredExpiry expiryHeap
	closerRefs    map[idleCloser]int
	resolve       singleflight.Group
}

var _ k8sapiproxy.UpstreamTransport = (*Transport)(nil)

type expiryItem struct {
	clusterID string
	expires   time.Time
	index     int
}

type expiryHeap []*expiryItem

func (h expiryHeap) Len() int           { return len(h) }
func (h expiryHeap) Less(i, j int) bool { return h[i].expires.Before(h[j].expires) }
func (h expiryHeap) Swap(i, j int) {
	h[i], h[j] = h[j], h[i]
	h[i].index = i
	h[j].index = j
}
func (h *expiryHeap) Push(x any) {
	it := x.(*expiryItem)
	it.index = len(*h)
	*h = append(*h, it)
}
func (h *expiryHeap) Pop() any {
	old := *h
	n := len(old)
	it := old[n-1]
	old[n-1] = nil
	it.index = -1
	*h = old[:n-1]
	return it
}

type cachedTransport struct {
	target *url.URL
	rt     *roundTrippers
	dns    bool
	caData []byte
}

func (c cachedTransport) matches(target *url.URL, dns bool, caData []byte) bool {
	return c.rt != nil && c.dns == dns && c.target != nil &&
		c.target.Scheme == target.Scheme && c.target.Host == target.Host &&
		bytes.Equal(c.caData, caData)
}

type retiredEntry struct {
	cachedTransport
	heapItem *expiryItem
}

type clusterEntry struct {
	cachedTransport
	err      error
	resolved time.Time
	expires  time.Time
	heapItem *expiryItem
}

// defaultCredentials is a TokenSource over Application Default Credentials that looks them
// up on the first Token call rather than when the Transport is built. It serves a caller of
// New that passes no Config.TokenSource. A lookup that fails is tried again on the next
// call, which finds a credentials file written since; whether a metadata server exists is
// probed once per process, so one that appears later is not found without a restart.
type defaultCredentials struct {
	find func() (oauth2.TokenSource, error)

	mu     sync.Mutex
	source oauth2.TokenSource
}

func newDefaultCredentials() *defaultCredentials {
	return &defaultCredentials{find: func() (oauth2.TokenSource, error) {
		// The source outlives the request that first needs it and refreshes its token on
		// later ones, so it is not tied to that request's context.
		return google.DefaultTokenSource(context.Background(), cloudPlatformScope)
	}}
}

func (d *defaultCredentials) Token() (*oauth2.Token, error) {
	d.mu.Lock()
	source := d.source
	if source == nil {
		found, err := d.find()
		if err != nil {
			d.mu.Unlock()
			return nil, fmt.Errorf("%s: %w", adcNotFound, err)
		}
		source, d.source = found, found
	}
	d.mu.Unlock()
	return source.Token()
}

// New returns a Transport. It reads the in-cluster configuration up front, so a pod missing
// it fails at startup rather than per request. Google credentials are not needed to start:
// without Config.TokenSource, Application Default Credentials are looked up when a gke_
// cluster is first requested, and a request for one fails with the reason when there are
// none, while in-cluster requests keep being served.
func New(_ context.Context, cfg Config) (*Transport, error) {
	inCluster := cfg.InCluster
	if inCluster == nil {
		var err error
		if inCluster, err = rest.InClusterConfig(); err != nil {
			return nil, fmt.Errorf("in-cluster config: %w", err)
		}
	}
	target, err := targetURL(inCluster.Host)
	if err != nil {
		return nil, fmt.Errorf("in-cluster host: %w", err)
	}
	inClusterRT, err := newRoundTrippers(inCluster)
	if err != nil {
		return nil, fmt.Errorf("in-cluster transport: %w", err)
	}
	if cfg.HostClusterID != "" {
		if _, err := parseGKEClusterID(cfg.HostClusterID); err != nil {
			return nil, fmt.Errorf("host cluster ID: %w", err)
		}
	}
	tokens := cfg.TokenSource
	if tokens == nil {
		tokens = newDefaultCredentials()
	}
	apiURL := strings.TrimRight(cfg.ContainerAPIURL, "/")
	if apiURL == "" {
		apiURL = defaultContainerAPIURL
	}
	if u, err := url.Parse(apiURL); err != nil || u.Scheme != httpsScheme || u.Host == "" {
		// The Container API is sent the proxy's Google token.
		return nil, errors.New("container API URL must be https")
	}
	if err := k8sapiproxy.ValidateUserAgentSuffix(cfg.UserAgent); err != nil {
		return nil, fmt.Errorf("invalid Config.UserAgent: %w", err)
	}
	ttl := cfg.EndpointTTL
	if ttl <= 0 {
		ttl = defaultEndpointTTL
	}
	tr := &Transport{
		hostClusterID:   cfg.HostClusterID,
		inClusterTarget: target,
		inClusterRT:     inClusterRT,
		tokens:          tokens,
		discovery:       &http.Client{Transport: &oauth2.Transport{Source: tokens}, Timeout: discoveryTimeout},
		containerAPIURL: apiURL,
		userAgent:       cfg.UserAgent,
		endpointTTL:     ttl,
		maxRetired:      maxRetiredTransports,
		clusters:        make(map[string]clusterEntry),
		retired:         make(map[string]retiredEntry),
		expiry:          make(expiryHeap, 0),
		retiredExpiry:   make(expiryHeap, 0),
		closerRefs:      make(map[idleCloser]int),
		now:             time.Now,
	}
	// Retain inClusterRT's underlying closers when client-go built standard *http.Transports so
	// evicting a GKE cluster entry that happens to share inCluster's CA cannot close idle
	// connections on inClusterRT.
	if inCluster.Transport == nil {
		tr.retainRTLocked(inClusterRT)
	}
	return tr, nil
}

// RoundTripCluster sends req to the cluster clusterID names: the proxy's own cluster for
// k8sapiproxy.InClusterID or HostClusterID, and a GKE cluster's control plane for any other
// gke_ ID. A kind- context has no upstream here.
func (t *Transport) RoundTripCluster(ctx context.Context, clusterID string, req *http.Request) (*http.Response, error) {
	var target *url.URL
	var rt *roundTrippers
	var resolved time.Time
	switch {
	case clusterID == k8sapiproxy.InClusterID || t.hostClusterID != "" && clusterID == t.hostClusterID:
		target, rt = t.inClusterTarget, t.inClusterRT
	case strings.HasPrefix(clusterID, kindClusterPrefix):
		return nil, fmt.Errorf("cluster %q: kind clusters have no upstream", clusterID)
	default:
		entry, err := t.cluster(ctx, clusterID)
		if err != nil {
			return nil, err
		}
		target, rt, resolved = entry.target, entry.rt, entry.resolved
	}

	out := req.Clone(ctx)
	out.URL.Scheme, out.URL.Host = target.Scheme, target.Host
	out.Host = ""
	// client-go's bearer token round tripper keeps an Authorization header it finds, so a
	// caller's credential must not reach it even if a caller of this method left one.
	out.Header.Del(authorizationHeader)
	// For a handler that asks (k8sapiproxy.Config.ConnectFailureTTL), a failure to connect
	// comes back as a *k8sapiproxy.UpstreamConnectError, which it counts towards answering
	// the cluster's requests without calling here. An upgrade is left out: it dials a
	// connection of its own every time, so its failure says nothing about the pooled
	// connections the cluster's other requests use. The transports stay as client-go builds
	// them: its 30-second dial and 10-second TLS handshake timeouts, and no
	// response-header timeout, which would cut off a slow list.
	var resp *http.Response
	var err error
	if isUpgrade(out) {
		resp, err = rt.forRequest(out).RoundTrip(out)
	} else {
		resp, err = k8sapiproxy.RoundTripUpstream(rt.forRequest(out), out)
	}
	if err != nil {
		if ctx.Err() == nil && target != t.inClusterTarget {
			// The endpoint may have moved, as when a cluster is recreated; resolve it again,
			// though no sooner than a failed resolution would be retried.
			t.forget(clusterID, rt, resolved)
		}
		return nil, err
	}
	if isRedirect(resp.StatusCode) {
		// The proxy does not follow a redirect, and relaying one would hand the caller an
		// upstream address.
		_ = resp.Body.Close()
		return nil, fmt.Errorf("cluster %q answered with a redirect (%d)", clusterID, resp.StatusCode)
	}
	return resp, nil
}

// cluster returns the cached endpoint for a GKE cluster, resolving it when it is missing or
// stale. Concurrent callers share one resolution, which runs on its own deadline so that a
// caller giving up does not fail the others.
func (t *Transport) cluster(ctx context.Context, clusterID string) (clusterEntry, error) {
	if entry, ok := t.cached(clusterID); ok {
		return entry, entry.err
	}
	ch := t.resolve.DoChan(clusterID, func() (any, error) {
		if entry, ok := t.cached(clusterID); ok {
			return entry, nil
		}
		rctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), discoveryTimeout)
		defer cancel()
		return t.resolveAndStore(rctx, clusterID), nil
	})
	select {
	case res := <-ch:
		entry := res.Val.(clusterEntry)
		return entry, entry.err
	case <-ctx.Done():
		return clusterEntry{}, ctx.Err()
	}
}

func (t *Transport) cached(clusterID string) (clusterEntry, bool) {
	t.mu.RLock()
	entry, ok := t.clusters[clusterID]
	t.mu.RUnlock()
	return entry, ok && t.now().Before(entry.expires)
}

func (t *Transport) retainRTLocked(rt *roundTrippers) {
	if rt == nil {
		return
	}
	if t.closerRefs == nil {
		t.closerRefs = make(map[idleCloser]int)
	}
	if rt.rtCloser != nil {
		t.closerRefs[rt.rtCloser]++
	}
	if rt.upgradeCloser != nil {
		t.closerRefs[rt.upgradeCloser]++
	}
}

func (t *Transport) releaseRTLocked(rt *roundTrippers, stale *[]idleCloser) {
	if rt == nil {
		return
	}
	release := func(c idleCloser) {
		if c == nil {
			return
		}
		if n := t.closerRefs[c] - 1; n <= 0 {
			delete(t.closerRefs, c)
			*stale = append(*stale, c)
		} else {
			t.closerRefs[c] = n
		}
	}
	release(rt.rtCloser)
	release(rt.upgradeCloser)
}

func closeIdleAll(closers []idleCloser) {
	for _, c := range closers {
		c.CloseIdleConnections()
	}
}

// refreshIfUnchanged atomically promotes an existing active or retired transport back into
// t.clusters when rediscovery returned the same scheme, host, DNS mode, and CA bytes,
// avoiding any window where a concurrent retired sweep could close its idle connections.
func (t *Transport) refreshIfUnchanged(clusterID string, target *url.URL, dns bool, caData []byte) (clusterEntry, bool) {
	t.mu.Lock()
	var prev cachedTransport
	if entry, exists := t.clusters[clusterID]; exists && entry.err == nil {
		prev = entry.cachedTransport
	} else if ret, exists := t.retired[clusterID]; exists {
		prev = ret.cachedTransport
	}
	if !prev.matches(target, dns, caData) {
		t.mu.Unlock()
		return clusterEntry{}, false
	}
	now := t.now()
	entry := clusterEntry{
		cachedTransport: prev,
		resolved:        now,
		expires:         now.Add(t.endpointTTL),
	}
	stale := t.storeLocked(clusterID, entry, now)
	t.mu.Unlock()
	closeIdleAll(stale)
	return entry, true
}

// store caches entry and drops expired entries via the expiry min-heap, so cluster IDs a
// caller makes up do not accumulate. Expired active cluster transports are parked in
// t.retired (bounded by maxRetired and ordered in a second min-heap by old.expires +
// endpointTTL) so concurrent EndpointTTL wave refreshes can reuse unchanged transports
// without rebuilding TLS pools.
func (t *Transport) store(clusterID string, entry clusterEntry) {
	t.mu.Lock()
	stale := t.storeLocked(clusterID, entry, t.now())
	t.mu.Unlock()
	closeIdleAll(stale)
}

func (t *Transport) storeLocked(clusterID string, entry clusterEntry, now time.Time) []idleCloser {
	var stale []idleCloser
	// Retain entry's closers before releasing replaced entries so a reused *roundTrippers or
	// an underlying client-go tlsTransportCache *http.Transport still shared with entry (or
	// another cluster) never drops to zero and gets its idle connections closed.
	t.retainRTLocked(entry.rt)

	for len(t.expiry) > 0 && !now.Before(t.expiry[0].expires) {
		it := heap.Pop(&t.expiry).(*expiryItem)
		old, ok := t.clusters[it.clusterID]
		if !ok || old.heapItem != it {
			continue
		}
		delete(t.clusters, it.clusterID)
		retExp := old.expires.Add(t.endpointTTL)
		if it.clusterID != clusterID && old.err == nil && old.rt != nil && now.Before(retExp) {
			if t.retired == nil {
				t.retired = make(map[string]retiredEntry)
			}
			if prevRet, hadRet := t.retired[it.clusterID]; hadRet {
				if prevRet.heapItem != nil && prevRet.heapItem.index >= 0 {
					heap.Remove(&t.retiredExpiry, prevRet.heapItem.index)
				}
				t.releaseRTLocked(prevRet.rt, &stale)
			}
			retItem := &expiryItem{clusterID: it.clusterID, expires: retExp}
			heap.Push(&t.retiredExpiry, retItem)
			// old.rt moves 1-for-1 from t.clusters to t.retired, so closerRefs stays unchanged.
			t.retired[it.clusterID] = retiredEntry{
				cachedTransport: old.cachedTransport,
				heapItem:        retItem,
			}
		} else {
			t.releaseRTLocked(old.rt, &stale)
		}
	}
	if prev, ok := t.clusters[clusterID]; ok {
		t.releaseRTLocked(prev.rt, &stale)
		if prev.heapItem != nil && prev.heapItem.index >= 0 {
			prev.heapItem.expires = entry.expires
			entry.heapItem = prev.heapItem
			heap.Fix(&t.expiry, prev.heapItem.index)
		}
	}
	if ret, ok := t.retired[clusterID]; ok {
		delete(t.retired, clusterID)
		if ret.heapItem != nil && ret.heapItem.index >= 0 {
			heap.Remove(&t.retiredExpiry, ret.heapItem.index)
		}
		t.releaseRTLocked(ret.rt, &stale)
	}
	for len(t.retiredExpiry) > 0 && !now.Before(t.retiredExpiry[0].expires) {
		it := heap.Pop(&t.retiredExpiry).(*expiryItem)
		if ret, ok := t.retired[it.clusterID]; ok && ret.heapItem == it {
			delete(t.retired, it.clusterID)
			t.releaseRTLocked(ret.rt, &stale)
		}
	}
	maxRetired := t.maxRetired
	if maxRetired <= 0 {
		maxRetired = maxRetiredTransports
	}
	for len(t.retired) > maxRetired && len(t.retiredExpiry) > 0 {
		it := heap.Pop(&t.retiredExpiry).(*expiryItem)
		if ret, ok := t.retired[it.clusterID]; ok && ret.heapItem == it {
			delete(t.retired, it.clusterID)
			t.releaseRTLocked(ret.rt, &stale)
		}
	}
	if entry.heapItem == nil {
		it := &expiryItem{clusterID: clusterID, expires: entry.expires}
		entry.heapItem = it
		heap.Push(&t.expiry, it)
	}
	t.clusters[clusterID] = entry
	return stale
}

// forget shortens the entry holding rt from resolved to expire failureTTL after it was
// resolved, so an endpoint that cannot be dialled costs a Container API call at most that
// often, while a stale failure from before an unchanged TTL refresh cannot shorten the newer
// entry.
func (t *Transport) forget(clusterID string, rt *roundTrippers, resolved time.Time) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if entry, ok := t.clusters[clusterID]; ok && entry.rt == rt && entry.resolved.Equal(resolved) {
		if retry := entry.resolved.Add(failureTTL); retry.Before(entry.expires) {
			entry.expires = retry
			if entry.heapItem != nil && entry.heapItem.index >= 0 {
				entry.heapItem.expires = retry
				heap.Fix(&t.expiry, entry.heapItem.index)
			}
			t.clusters[clusterID] = entry
		}
	}
}

func (t *Transport) resolveAndStore(ctx context.Context, clusterID string) clusterEntry {
	// Entries are stamped when the resolution ends, so a describe slower than failureTTL is
	// still cached.
	fail := func(err error) clusterEntry {
		now := t.now()
		entry := clusterEntry{err: fmt.Errorf("cluster %q: %w", clusterID, err), resolved: now, expires: now.Add(failureTTL)}
		t.store(clusterID, entry)
		return entry
	}
	coords, err := parseGKEClusterID(clusterID)
	if err != nil {
		return fail(err)
	}
	ep, err := t.discover(ctx, coords)
	if err != nil {
		return fail(err)
	}
	target, err := targetURL(ep.host)
	if err != nil {
		return fail(err)
	}
	caData := ep.caData
	if ep.dns {
		caData = t.dnsCAData
	}
	if entry, ok := t.refreshIfUnchanged(clusterID, target, ep.dns, caData); ok {
		return entry
	}
	rt, err := newRoundTrippers(&rest.Config{
		Host:            target.String(),
		TLSClientConfig: rest.TLSClientConfig{CAData: caData},
		WrapTransport: func(base http.RoundTripper) http.RoundTripper {
			return &oauth2.Transport{Source: t.tokens, Base: base}
		},
	})
	if err != nil {
		return fail(err)
	}
	now := t.now()
	entry := clusterEntry{
		cachedTransport: cachedTransport{
			target: target,
			rt:     rt,
			dns:    ep.dns,
			caData: caData,
		},
		resolved: now,
		expires:  now.Add(t.endpointTTL),
	}
	t.store(clusterID, entry)
	return entry
}

type idleCloser interface {
	CloseIdleConnections()
}

// unwrapIdleCloser walks a client-go/oauth2 wrapper chain to find an underlying
// CloseIdleConnections implementation without ever closing process-global http.DefaultTransport.
func unwrapIdleCloser(rt http.RoundTripper) idleCloser {
	for range maxTransportWrapDepth {
		if rt == nil || rt == http.DefaultTransport {
			return nil
		}
		if c, ok := rt.(idleCloser); ok {
			return c
		}
		switch v := rt.(type) {
		case *oauth2.Transport:
			rt = v.Base
		case utilnet.RoundTripperWrapper:
			rt = v.WrappedRoundTripper()
		default:
			return nil
		}
	}
	return nil
}

// roundTrippers holds a cluster's transport and an HTTP/1.1-only one for upgrades. client-go
// offers HTTP/2, which the API server accepts, and net/http keeps an upgrade other than
// WebSocket on that connection, where the HTTP/2 transport refuses an Upgrade header: a SPDY
// exec, attach or port-forward would fail.
type roundTrippers struct {
	rt, upgrade             http.RoundTripper
	rtCloser, upgradeCloser idleCloser
}

func newRoundTrippers(cfg *rest.Config) (*roundTrippers, error) {
	rt, err := rest.TransportFor(cfg)
	if err != nil {
		return nil, err
	}
	h1 := rest.CopyConfig(cfg)
	h1.NextProtos = []string{http1Proto}
	upgrade, err := rest.TransportFor(h1)
	if err != nil {
		return nil, err
	}
	// Without custom CA roots, client-go returns process-global transports
	// (http.DefaultTransport for rt and a shared NextProtos=["http/1.1"] cache entry for
	// upgrade); leave idle closers nil so one cluster's eviction never closes idle
	// connections shared across other DNS-endpoint clusters or discovery.
	var rtCloser, upgradeCloser idleCloser
	if len(cfg.TLSClientConfig.CAData) > 0 || cfg.TLSClientConfig.CAFile != "" {
		rtCloser = unwrapIdleCloser(rt)
		upgradeCloser = unwrapIdleCloser(upgrade)
	}
	return &roundTrippers{
		rt:            rt,
		upgrade:       upgrade,
		rtCloser:      rtCloser,
		upgradeCloser: upgradeCloser,
	}, nil
}

func (r *roundTrippers) forRequest(req *http.Request) http.RoundTripper {
	if isUpgrade(req) {
		return r.upgrade
	}
	return r.rt
}

// isUpgrade reports a request that asks to switch protocols, which goes over r.upgrade.
func isUpgrade(req *http.Request) bool {
	return httpguts.HeaderValuesContainsToken(req.Header[connectionHeader], upgradeToken)
}

// targetURL parses an API server address, adding https:// to a bare host or IP address, and
// refuses any other scheme and any path.
func targetURL(host string) (*url.URL, error) {
	if ip := net.ParseIP(host); ip != nil && ip.To4() == nil {
		host = "[" + host + "]"
	}
	if !strings.Contains(host, schemeSeparator) {
		host = httpsScheme + schemeSeparator + host
	}
	u, err := url.Parse(host)
	if err != nil {
		return nil, err
	}
	if u.Scheme != httpsScheme || u.Host == "" || strings.Trim(u.Path, "/") != "" || u.User != nil {
		return nil, errors.New("API server address must be https://host[:port]")
	}
	return &url.URL{Scheme: u.Scheme, Host: u.Host}, nil
}

func isRedirect(code int) bool {
	return code >= http.StatusMultipleChoices && code < http.StatusBadRequest && code != http.StatusNotModified
}
