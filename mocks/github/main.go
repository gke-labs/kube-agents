// Copyright 2026 The Kubernetes Authors.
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
	"flag"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const (
	defaultListenAddr      = ":8443"
	defaultMintyListenAddr = ":8080"
	defaultDataDir         = "/data"
	defaultPublicHost      = "github.com"
	defaultBotLogin        = "kube-agents-evals[bot]"
	readHeaderTimeout      = 30 * time.Second
	shutdownTimeout        = 10 * time.Second
	errChannelSize         = 2
)

func envOrDefault(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func main() {
	var (
		listenAddr = flag.String("listen", envOrDefault("MOCK_GITHUB_LISTEN", defaultListenAddr), "Address for the GitHub HTTP/HTTPS API and git smart HTTP server")
		mintyAddr  = flag.String("minty-listen", envOrDefault("MOCK_GITHUB_MINTY_LISTEN", defaultMintyListenAddr), "Optional plain-HTTP address serving Minty /token (empty disables)")
		dataDir    = flag.String("data-dir", envOrDefault("MOCK_GITHUB_DATA_DIR", defaultDataDir), "Persistent data directory for bare git repos and JSON state files")
		publicHost = flag.String("public-host", envOrDefault("MOCK_GITHUB_PUBLIC_HOST", defaultPublicHost), "Hostname emitted in html_url links")
		botLogin   = flag.String("bot-login", envOrDefault("MOCK_GITHUB_BOT_LOGIN", defaultBotLogin), "Bot login used for authenticated API writes and GraphQL viewer")
		seedRepo   = flag.String("seed-repo", envOrDefault("MOCK_GITHUB_SEED_REPO", ""), "Optional owner/repo to pre-seed on startup and reset")
		seedDir    = flag.String("seed-dir", envOrDefault("MOCK_GITHUB_SEED_DIR", ""), "Optional directory of files committed to main on initial seed and reset")
		certFile   = flag.String("cert-file", envOrDefault("MOCK_GITHUB_CERT_FILE", ""), "Optional TLS certificate PEM path (empty serves plain HTTP)")
		keyFile    = flag.String("key-file", envOrDefault("MOCK_GITHUB_KEY_FILE", ""), "Optional TLS private key PEM path (empty serves plain HTTP)")
		gitBackend = flag.String("git-http-backend", envOrDefault("MOCK_GITHUB_GIT_HTTP_BACKEND", ""), "Path to git-http-backend binary (auto-detected if empty)")
	)
	flag.Parse()

	store, err := NewStore(*dataDir, *seedRepo, *seedDir)
	if err != nil {
		log.Fatalf("initialize store: %v", err)
	}

	server := NewServer(store, ServerConfig{
		PublicHost: *publicHost,
		BotLogin:   *botLogin,
		GitBackend: *gitBackend,
	})

	mainHTTP := &http.Server{
		Addr:              *listenAddr,
		Handler:           server,
		ReadHeaderTimeout: readHeaderTimeout,
	}

	errCh := make(chan error, errChannelSize)
	go func() {
		if *certFile != "" && *keyFile != "" {
			log.Printf("mock-github listening on https://%q (public-host=%q data-dir=%q)", sanitizeLogValue(*listenAddr), sanitizeLogValue(*publicHost), sanitizeLogValue(*dataDir)) // #nosec G706 -- sanitized startup flags quoted with %q
			errCh <- mainHTTP.ListenAndServeTLS(*certFile, *keyFile)
		} else {
			log.Printf("mock-github listening on http://%q (public-host=%q data-dir=%q)", sanitizeLogValue(*listenAddr), sanitizeLogValue(*publicHost), sanitizeLogValue(*dataDir)) // #nosec G706 -- sanitized startup flags quoted with %q
			errCh <- mainHTTP.ListenAndServe()
		}
	}()

	var mintyHTTP *http.Server
	if *mintyAddr != "" && *mintyAddr != *listenAddr {
		mintyHTTP = &http.Server{
			Addr:              *mintyAddr,
			Handler:           server.MintyHandler(),
			ReadHeaderTimeout: readHeaderTimeout,
		}
		go func() {
			log.Printf("mock-github minty listening on http://%q/token", sanitizeLogValue(*mintyAddr)) // #nosec G706 -- sanitized startup flag quoted with %q
			errCh <- mintyHTTP.ListenAndServe()
		}()
	}

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	select {
	case sig := <-sigCh:
		log.Printf("shutting down on signal %s", sig)
	case err := <-errCh:
		if err != nil && err != http.ErrServerClosed {
			log.Fatalf("server error: %v", err)
		}
	}

	ctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	_ = mainHTTP.Shutdown(ctx)
	if mintyHTTP != nil {
		_ = mintyHTTP.Shutdown(ctx)
	}
}
