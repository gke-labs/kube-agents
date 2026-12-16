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

// Command mock-fleet runs the procedural multi-cluster Kubernetes API farm,
// mock GCP and GitHub APIs, and TLS-terminating egress proxy for scale testing.
package main

import (
	"context"
	"flag"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const (
	defaultProxyAddr        = ":3128"
	defaultAdminAddr        = ":8090"
	shutdownTimeout         = 5 * time.Second
	serverReadHeaderTimeout = 10 * time.Second
	serverIdleTimeout       = 60 * time.Second
	serverErrBuffer         = 2
)

func main() {
	proxyAddr := flag.String("proxy-addr", defaultProxyAddr, "listen address for the HTTPS CONNECT egress proxy")
	adminAddr := flag.String("admin-addr", defaultAdminAddr, "listen address for the internal /admin and /metrics API")
	profilePath := flag.String("profile", "", "optional JSON FleetConfig profile path")
	caCertOut := flag.String("ca-cert-out", "", "path to write the generated ephemeral CA PEM certificate")
	requireAuth := flag.Bool("require-auth", false, "require an Authorization header with a token on proxied calls; the token endpoints and the metadata server are exempt")
	flag.Parse()

	cfg, err := loadFleetConfig(*profilePath)
	if err != nil {
		log.Fatalf("mock-fleet: load config: %v", err)
	}

	ca, err := newEphemeralCA()
	if err != nil {
		log.Fatalf("mock-fleet: generate CA: %v", err)
	}
	if err := ca.WriteCertFile(*caCertOut); err != nil {
		log.Fatalf("mock-fleet: write CA cert: %v", err)
	}

	store := newConfigStore(cfg)
	if *requireAuth {
		store.PinRequireAuth()
	}
	farm := newClusterFarm(store)
	gcp := newGCPHandler(store, ca, farm)
	gh := newGitHubHandler(store)
	proxy := newEgressProxy(store, ca, farm, gcp, gh)

	proxySrv := &http.Server{
		Addr:              *proxyAddr,
		Handler:           proxy,
		ReadHeaderTimeout: serverReadHeaderTimeout,
		IdleTimeout:       serverIdleTimeout,
	}
	adminSrv := &http.Server{
		Addr:              *adminAddr,
		Handler:           proxy.AdminHandler(),
		ReadHeaderTimeout: serverReadHeaderTimeout,
		IdleTimeout:       serverIdleTimeout,
	}

	errCh := make(chan error, serverErrBuffer)
	go func() {
		log.Printf("mock-fleet: egress proxy listening on %s (clusters=%d nodes=%d nodePools=%d)", *proxyAddr, cfg.Clusters, cfg.NodesPerCluster, cfg.NodePoolsPerCluster)
		if err := proxySrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			errCh <- err
		}
	}()
	go func() {
		log.Printf("mock-fleet: admin/metrics listening on %s", *adminAddr)
		if err := adminSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			errCh <- err
		}
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	select {
	case sig := <-sigCh:
		log.Printf("mock-fleet: received %s, shutting down", sig)
	case err := <-errCh:
		log.Fatalf("mock-fleet: server error: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	_ = proxySrv.Shutdown(ctx)
	_ = proxy.Shutdown(ctx)
	_ = adminSrv.Shutdown(ctx)
}
