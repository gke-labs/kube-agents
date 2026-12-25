// Copyright 2026 The Kubernetes Authors.
// Licensed under the Apache License, Version 2.0 (the "License");

package main

import (
	"cmp"
	"context"
	"errors"
	"flag"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const (
	readHeaderTimeout = 15 * time.Second
	shutdownTimeout   = 10 * time.Second
	serverCount       = 2
)

func main() {
	listenAddr := flag.String("listen", cmp.Or(os.Getenv("MOCK_GITHUB_LISTEN"), ":8443"), "GHES listen address")
	tokenAddr := flag.String("token-listen", cmp.Or(os.Getenv("MOCK_GITHUB_TOKEN_LISTEN"), ":8080"), "token broker and metadata listen address")
	publicHost := flag.String("public-host", os.Getenv("MOCK_GITHUB_PUBLIC_HOST"), "public GHES hostname")
	owner := flag.String("owner", cmp.Or(os.Getenv("MOCK_GITHUB_OWNER"), "eval-org"), "repo owner")
	repo := flag.String("repo", cmp.Or(os.Getenv("MOCK_GITHUB_REPO"), "eval-infra"), "repo name")
	reposDir := flag.String("repos-dir", cmp.Or(os.Getenv("MOCK_GITHUB_REPOS_DIR"), "/var/lib/mock-github/repos"), "bare repos dir")
	flag.Parse()

	logger := log.New(os.Stderr, "[mock-github] ", log.LstdFlags|log.LUTC)
	srv, err := New(Config{PublicHost: *publicHost, Owner: *owner, Repo: *repo, ReposDir: *reposDir, Logger: logger})
	if err != nil {
		logger.Fatalf("init: %v", err)
	}

	ghesLn, err := net.Listen("tcp", *listenAddr)
	if err != nil {
		logger.Fatalf("listen %s: %v", *listenAddr, err)
	}
	tokenLn, err := net.Listen("tcp", *tokenAddr)
	if err != nil {
		logger.Fatalf("listen %s: %v", *tokenAddr, err)
	}

	ghesHTTP := &http.Server{Handler: srv, ReadHeaderTimeout: readHeaderTimeout}
	tokenHTTP := &http.Server{Handler: srv.TokenBrokerHandler(), ReadHeaderTimeout: readHeaderTimeout}

	errCh := make(chan error, serverCount)
	go func() { errCh <- ghesHTTP.Serve(ghesLn) }()
	go func() { errCh <- tokenHTTP.Serve(tokenLn) }()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	select {
	case <-sigCh:
	case serveErr := <-errCh:
		if serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
			logger.Fatalf("serve: %v", serveErr)
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	_ = ghesHTTP.Shutdown(ctx)
	_ = tokenHTTP.Shutdown(ctx)
}
