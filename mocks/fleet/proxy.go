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
	"bufio"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	connectEstablishedLine   = "HTTP/1.1 200 Connection Established\r\n\r\n"
	authHeaderName           = "Authorization"
	bearerPrefixLower        = "bearer "
	tokenPrefixLower         = "token "
	unmockedHostMessage      = "mock-egress-proxy: unmocked external host refused (fail-closed)"
	missingAuthMessage       = "mock-egress-proxy: missing Authorization header"
	methodNotAllowedMessage  = "method not allowed"
	hijackUnsupportedMessage = "hijacking not supported"
	injectCountParam         = "count"
	metadataFlavorMessage    = "missing Metadata-Flavor: Google header"
	injectCountMessage       = "invalid count: must be a positive number"
	leafCertFailedMessage    = "mock-egress-proxy: cannot mint a certificate for this host"
	connectHandshakeTimeout  = 10 * time.Second
	adminConfigPath          = "/admin/config"
	adminExpirePath          = "/admin/expire"
	adminInjectPath          = "/admin/inject-events"
	adminStatsPath           = "/admin/stats"
	adminCACertPath          = "/admin/ca.crt"
	metricsPath              = "/metrics"
	healthzPath              = "/healthz"
	contentTypePEM           = "application/x-pem-file"
	contentTypeProm          = "text/plain; version=0.0.4"
	metadataHost             = "metadata.google.internal"
	metadataIP               = "169.254.169.254"
	metadataPrefix           = "/computeMetadata/"
	metadataFlavorHeader     = "Metadata-Flavor"
	metadataFlavorValue      = "Google"
	metadataTokenPath        = "/computeMetadata/v1/instance/service-accounts/default/token"
	metadataEmailPath        = "/computeMetadata/v1/instance/service-accounts/default/email"
	metadataScopesPath       = "/computeMetadata/v1/instance/service-accounts/default/scopes"
	metadataUniversePath     = "/computeMetadata/v1/universe/universe-domain"
	metadataProjectPath      = "/computeMetadata/v1/project/project-id"
	metadataAccountEmail     = "mock-fleet-gsa@mock-fleet-project.iam.gserviceaccount.com"
	metadataUniverseDomain   = "googleapis.com"
	metadataTokenSeconds     = 3600
	githubWebHost            = "github.com"
	githubDomainPrefix       = "github."
	tunnelChanBuffer         = 256
)

type tunnelHostCtxKey struct{}

type taggedConn struct {
	net.Conn
	targetHost string
}

type tunnelAddr string

func (a tunnelAddr) Network() string { return "tcp" }
func (a tunnelAddr) String() string  { return string(a) }

type tunnelListener struct {
	ch        chan net.Conn
	done      chan struct{}
	closeOnce sync.Once
	addr      net.Addr
}

func newTunnelListener() *tunnelListener {
	return &tunnelListener{
		ch:   make(chan net.Conn, tunnelChanBuffer),
		done: make(chan struct{}),
		addr: tunnelAddr("mock-egress-tunnel"),
	}
}

func (l *tunnelListener) Accept() (net.Conn, error) {
	select {
	case conn := <-l.ch:
		return conn, nil
	case <-l.done:
		return nil, net.ErrClosed
	}
}

// Enqueue hands conn to the server, or reports false when the listener is
// closed and the caller keeps the connection. A connection queued while the
// listener closes is closed here: nothing would accept it.
func (l *tunnelListener) Enqueue(conn net.Conn) bool {
	select {
	case <-l.done:
		return false
	default:
	}
	select {
	case <-l.done:
		return false
	case l.ch <- conn:
		select {
		case <-l.done:
			l.drain()
		default:
		}
		return true
	}
}

// drain closes every connection that is queued and not accepted.
func (l *tunnelListener) drain() {
	for {
		select {
		case conn := <-l.ch:
			_ = conn.Close()
		default:
			return
		}
	}
}

func (l *tunnelListener) Close() error {
	l.closeOnce.Do(func() {
		close(l.done)
	})
	l.drain()
	return nil
}

func (l *tunnelListener) Addr() net.Addr { return l.addr }

// EgressProxy intercepts HTTPS CONNECT and HTTP proxy calls, routes known
// GCP, GitHub, and cluster (c-NNNN.<cluster_domain>) hosts to in-process handlers, and
// fails closed with HTTP 502 on any unmocked external host.
type EgressProxy struct {
	store  *ConfigStore
	ca     *EphemeralCA
	farm   *ClusterFarm
	gcp    *GCPHandler
	github *GitHubHandler

	// tunnelMu guards the three fields below: a CONNECT that finishes its
	// handshake starts the tunnel server while Shutdown may be reading it.
	tunnelMu     sync.Mutex
	tunnelClosed bool
	tunnelLn     *tunnelListener
	tunnelSrv    *http.Server

	totalRequests    atomic.Int64
	connectTunnels   atomic.Int64
	unmockedRefusals atomic.Int64
	missingAuthCount atomic.Int64
}

func newEgressProxy(store *ConfigStore, ca *EphemeralCA, farm *ClusterFarm, gcp *GCPHandler, github *GitHubHandler) *EgressProxy {
	return &EgressProxy{
		store:  store,
		ca:     ca,
		farm:   farm,
		gcp:    gcp,
		github: github,
	}
}

// ensureTunnelServer starts the tunnel server on first use and returns its
// listener, or nil after Shutdown: a handshake that ends after Shutdown
// starts no server.
func (p *EgressProxy) ensureTunnelServer() *tunnelListener {
	p.tunnelMu.Lock()
	defer p.tunnelMu.Unlock()
	if p.tunnelClosed {
		return nil
	}
	if p.tunnelLn == nil {
		p.tunnelLn = newTunnelListener()
		p.tunnelSrv = &http.Server{
			ReadHeaderTimeout: serverReadHeaderTimeout,
			IdleTimeout:       serverIdleTimeout,
			ConnContext: func(ctx context.Context, c net.Conn) context.Context {
				if tc, ok := c.(*taggedConn); ok {
					return context.WithValue(ctx, tunnelHostCtxKey{}, tc.targetHost)
				}
				return ctx
			},
			Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				targetHost, _ := r.Context().Value(tunnelHostCtxKey{}).(string)
				if targetHost == "" {
					targetHost = stripPort(r.Host)
				}
				p.dispatchHost(targetHost, w, r)
			}),
		}
		srv, ln := p.tunnelSrv, p.tunnelLn
		go func() {
			_ = srv.Serve(ln)
		}()
	}
	return p.tunnelLn
}

// Shutdown drains hijacked TLS tunnels cleanly.
func (p *EgressProxy) Shutdown(ctx context.Context) error {
	p.tunnelMu.Lock()
	p.tunnelClosed = true
	srv, ln := p.tunnelSrv, p.tunnelLn
	p.tunnelMu.Unlock()
	if srv == nil {
		return nil
	}
	err := srv.Shutdown(ctx)
	_ = ln.Close()
	if errors.Is(err, http.ErrServerClosed) || errors.Is(err, net.ErrClosed) {
		return nil
	}
	return err
}

func stripPort(hostport string) string {
	if host, _, err := net.SplitHostPort(hostport); err == nil {
		return strings.ToLower(host)
	}
	return strings.ToLower(hostport)
}

func (p *EgressProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodConnect {
		p.handleConnect(w, r)
		return
	}
	host := stripPort(r.Host)
	if host == "" && r.URL != nil {
		host = stripPort(r.URL.Host)
	}
	// The same host check as a CONNECT, before the authorization check: a
	// request for a host the mock does not serve is unmocked egress, with or
	// without a token.
	if !p.isMockedHost(host) {
		p.refuseUnmocked(w, host)
		return
	}
	p.dispatchHost(host, w, r)
}

// refuseUnmocked counts a request for a host that the mock does not serve and
// logs the host, so that a run with unmocked egress shows what was refused.
func (p *EgressProxy) refuseUnmocked(w http.ResponseWriter, host string) {
	p.unmockedRefusals.Add(1)
	log.Printf("%s: %s", unmockedHostMessage, strconv.Quote(host))
	http.Error(w, unmockedHostMessage+": "+host, http.StatusBadGateway)
}

func (p *EgressProxy) handleConnect(w http.ResponseWriter, r *http.Request) {
	p.connectTunnels.Add(1)
	host := stripPort(r.Host)
	if !p.isMockedHost(host) {
		p.refuseUnmocked(w, host)
		return
	}
	hj, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, hijackUnsupportedMessage, http.StatusInternalServerError)
		return
	}
	// The leaf is minted before the tunnel is promised, so a CA that can no
	// longer sign (it lives for caValidityDuration) answers 502 and not a 200
	// followed by a bare close.
	leafCert, err := p.ca.LeafCert(host)
	if err != nil {
		log.Printf("mock-fleet: CONNECT %q: no leaf certificate: %q", host, err) // #nosec G706 -- the host and the error are %q-quoted
		http.Error(w, leafCertFailedMessage, http.StatusBadGateway)
		return
	}
	clientConn, _, err := hj.Hijack()
	if err != nil {
		log.Printf("mock-fleet: CONNECT %q: hijack: %q", host, err) // #nosec G706 -- the host and the error are %q-quoted
		return
	}
	if _, err := io.WriteString(clientConn, connectEstablishedLine); err != nil {
		_ = clientConn.Close()
		return
	}
	tlsConn := tls.Server(clientConn, &tls.Config{
		MinVersion:   tls.VersionTLS12,
		Certificates: []tls.Certificate{*leafCert},
		NextProtos:   []string{"http/1.1"},
	})
	// A hijacked connection is outside the server's timeouts, so a client
	// that stalls in the handshake would hold the goroutine for good.
	_ = tlsConn.SetDeadline(time.Now().Add(connectHandshakeTimeout))
	if err := tlsConn.Handshake(); err != nil {
		log.Printf("mock-fleet: CONNECT %q: TLS handshake: %q", host, err) // #nosec G706 -- the host and the error are %q-quoted
		_ = tlsConn.Close()
		return
	}
	_ = tlsConn.SetDeadline(time.Time{})
	ln := p.ensureTunnelServer()
	if ln == nil || !ln.Enqueue(&taggedConn{Conn: tlsConn, targetHost: host}) {
		_ = tlsConn.Close()
	}
}

func (p *EgressProxy) isMockedHost(host string) bool {
	cfg := p.store.Get()
	switch host {
	case containerHost, pubsubHost, computeHost, crmHost, monitoringHost, loggingHost, oauth2Host, stsHost, githubAPIHost, githubWebHost, metadataHost, metadataIP:
		return true
	}
	if host == githubDomainPrefix+cfg.ClusterDomain {
		return true
	}
	if strings.HasSuffix(host, "."+cfg.ClusterDomain) {
		idx, ok := parseClusterIndex(host, cfg.ClusterDomain)
		return ok && idx <= cfg.Clusters
	}
	return false
}

func isGitHubHost(host, clusterDomain string) bool {
	return host == githubAPIHost || host == githubWebHost || host == githubDomainPrefix+clusterDomain
}

func hasValidAuthHeader(host, clusterDomain, rawAuth string) bool {
	auth := strings.TrimSpace(rawAuth)
	lower := strings.ToLower(auth)
	if strings.HasPrefix(lower, bearerPrefixLower) && len(strings.TrimSpace(auth[len(bearerPrefixLower):])) > 0 {
		return true
	}
	if isGitHubHost(host, clusterDomain) &&
		strings.HasPrefix(lower, tokenPrefixLower) &&
		len(strings.TrimSpace(auth[len(tokenPrefixLower):])) > 0 {
		return true
	}
	return false
}

func (p *EgressProxy) serveMetadata(w http.ResponseWriter, r *http.Request) {
	w.Header().Set(metadataFlavorHeader, metadataFlavorValue)
	// The metadata server is read-only, and it refuses a request without
	// the flavor header, so a client that stops sending it fails here too.
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		return
	}
	if r.Header.Get(metadataFlavorHeader) != metadataFlavorValue {
		http.Error(w, metadataFlavorMessage, http.StatusForbidden)
		return
	}
	switch r.URL.Path {
	case metadataTokenPath:
		w.Header().Set("Content-Type", contentTypeJSON)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token": syntheticBearerValue,
			"expires_in":   metadataTokenSeconds,
			"token_type":   "Bearer",
		})
	case metadataEmailPath:
		_, _ = io.WriteString(w, metadataAccountEmail)
	case metadataScopesPath:
		_, _ = io.WriteString(w, strings.Join(defaultOAuthScopes, "\n")+"\n")
	case metadataUniversePath:
		_, _ = io.WriteString(w, metadataUniverseDomain)
	case metadataProjectPath:
		_, _ = io.WriteString(w, p.store.Get().ProjectID)
	default:
		// The metadata server answers 404 for a path it does not have. A 200
		// here would hand a caller a body to use as a token or a zone.
		http.NotFound(w, r)
	}
}

func (p *EgressProxy) dispatchHost(host string, w http.ResponseWriter, r *http.Request) {
	p.totalRequests.Add(1)
	cfg := p.store.Get()
	skipAuth := host == oauth2Host || host == stsHost || host == metadataHost || host == metadataIP
	if cfg.RequireAuthHeader && !skipAuth {
		if !hasValidAuthHeader(host, cfg.ClusterDomain, r.Header.Get(authHeaderName)) {
			p.missingAuthCount.Add(1)
			http.Error(w, missingAuthMessage, http.StatusUnauthorized)
			return
		}
	}
	switch {
	case host == metadataHost || host == metadataIP:
		p.serveMetadata(w, r)
	case host == containerHost:
		p.gcp.ServeContainer(w, r)
	case host == pubsubHost:
		p.gcp.ServePubSub(w, r)
	case host == computeHost:
		p.gcp.ServeCompute(w, r)
	case host == crmHost:
		p.gcp.ServeCRM(w, r)
	case host == monitoringHost || host == loggingHost:
		p.gcp.ServeObservability(w, r)
	case host == oauth2Host || host == stsHost:
		p.gcp.ServeTokenEndpoint(w, r)
	case isGitHubHost(host, cfg.ClusterDomain):
		p.github.ServeHTTP(w, r)
	case strings.HasSuffix(host, "."+cfg.ClusterDomain):
		p.farm.ServeCluster(host, w, r)
	default:
		p.refuseUnmocked(w, host)
	}
}

// AdminHandler serves runtime profile mutation, fault triggers, CA retrieval,
// GCE metadata, healthz, and Prometheus metrics on the internal admin port
// (-admin-addr, :8090 by default).
func (p *EgressProxy) AdminHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc(healthzPath, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, "ok\n")
	})
	mux.HandleFunc(adminCACertPath, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Content-Type", contentTypePEM)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(p.ca.CertPEM())
	})
	mux.HandleFunc(metadataPrefix, p.serveMetadata)
	mux.HandleFunc(adminConfigPath, func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet:
			w.Header().Set("Content-Type", contentTypeJSON)
			_ = json.NewEncoder(w).Encode(p.store.Get())
		case http.MethodPost, http.MethodPut:
			// A config is applied whole: the body is read over the defaults,
			// not over the running config, so a profile that omits a chaos
			// field turns that chaos off. The --profile baseline is replaced
			// too. Only --require-auth survives, which the store pins.
			next := defaultFleetConfig()
			if err := decodeJSONObject(r.Body, &next); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			if err := validateFleetConfig(next); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			next = p.store.Set(next)
			p.farm.Reset()
			p.unmockedRefusals.Store(0)
			w.Header().Set("Content-Type", contentTypeJSON)
			_ = json.NewEncoder(w).Encode(next)
		default:
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
		}
	})
	mux.HandleFunc(adminExpirePath, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
			return
		}
		n := p.farm.ExpireAll()
		w.Header().Set("Content-Type", contentTypeJSON)
		_ = json.NewEncoder(w).Encode(map[string]int{"expired_clusters": n})
	})
	mux.HandleFunc(adminInjectPath, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, methodNotAllowedMessage, http.StatusMethodNotAllowed)
			return
		}
		perCluster := 1
		var reqBody struct {
			PerCluster *int `json:"per_cluster"`
		}
		// No body means one event per cluster, or the count in the query. A
		// body is one JSON object with a positive per_cluster: any other
		// body, or a count that is not a positive number, is refused,
		// because a typo would otherwise inject the wrong load.
		err := decodeJSONObject(r.Body, &reqBody)
		hasBody := !errors.Is(err, io.EOF)
		if hasBody && err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		rawCount := r.URL.Query().Get(injectCountParam)
		switch {
		case hasBody && (reqBody.PerCluster == nil || *reqBody.PerCluster < 1):
			http.Error(w, injectCountMessage, http.StatusBadRequest)
			return
		case hasBody:
			perCluster = *reqBody.PerCluster
		case rawCount != "":
			n, err := strconv.Atoi(rawCount)
			if err != nil || n < 1 {
				http.Error(w, injectCountMessage, http.StatusBadRequest)
				return
			}
			perCluster = n
		}
		n := p.farm.InjectEvents(perCluster)
		w.Header().Set("Content-Type", contentTypeJSON)
		_ = json.NewEncoder(w).Encode(map[string]int{"events_injected": n})
	})
	mux.HandleFunc(adminStatsPath, func(w http.ResponseWriter, _ *http.Request) {
		cfg := p.store.Get()
		w.Header().Set("Content-Type", contentTypeJSON)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"clusters_configured":  cfg.Clusters,
			"clusters_active":      p.farm.ActiveHandlers(),
			"total_requests":       p.totalRequests.Load(),
			"connect_tunnels":      p.connectTunnels.Load(),
			"unmocked_refusals":    p.unmockedRefusals.Load(),
			"missing_auth":         p.missingAuthCount.Load(),
			"k8s_requests":         p.farm.requests.Load(),
			"container_list_calls": p.gcp.containerListCalls.Load(),
			"container_get_calls":  p.gcp.containerGetCalls.Load(),
			"gcp_max_resp_bytes":   p.gcp.maxResponseBytes.Load(),
			"pubsub_pulls":         p.gcp.pubsubPullCalls.Load(),
			"pubsub_acks":          p.gcp.pubsubAckCalls.Load(),
			"github_requests":      p.github.requests.Load(),
			"github_issues_list":   p.github.issuesListReq.Load(),
			"github_pulls_list":    p.github.pullsListReq.Load(),
			"github_pull_gets":     p.github.pullGetReq.Load(),
			"github_comments":      p.github.commentsReq.Load(),
			"github_search":        p.github.searchReq.Load(),
		})
	})
	mux.HandleFunc(metricsPath, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", contentTypeProm)
		bw := bufio.NewWriter(w)
		fmt.Fprintf(bw, "# TYPE mock_egress_requests_total counter\nmock_egress_requests_total %d\n", p.totalRequests.Load())
		fmt.Fprintf(bw, "# TYPE mock_egress_unmocked_total counter\nmock_egress_unmocked_total %d\n", p.unmockedRefusals.Load())
		fmt.Fprintf(bw, "# TYPE mock_fleet_k8s_requests_total counter\nmock_fleet_k8s_requests_total %d\n", p.farm.requests.Load())
		fmt.Fprintf(bw, "# TYPE mock_fleet_active_clusters gauge\nmock_fleet_active_clusters %d\n", p.farm.ActiveHandlers())
		fmt.Fprintf(bw, "# TYPE mock_gcp_max_response_bytes gauge\nmock_gcp_max_response_bytes %d\n", p.gcp.maxResponseBytes.Load())
		fmt.Fprintf(bw, "# TYPE mock_github_requests_total counter\nmock_github_requests_total %d\n", p.github.requests.Load())
		_ = bw.Flush()
	})
	return mux
}
