// mock-slack is a local Slack Web API and Socket Mode emulator with a browser
// UI for testing the A2A chatops gateway without a real Slack workspace.
package main

import (
	"context"
	"errors"
	"flag"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const (
	envListenAddr         = "LISTEN_ADDR"
	envWorkspaceName      = "MOCK_SLACK_WORKSPACE"
	envDBPath             = "MOCK_SLACK_DB_PATH"
	httpReadHeaderTimeout = 10 * time.Second
	httpShutdownTimeout   = 5 * time.Second
	exitFailure           = 1
)

func main() {
	os.Exit(run())
}

func run() int {
	logger := slog.New(slog.NewTextHandler(os.Stderr, nil))
	slog.SetDefault(logger)

	listenDefault := os.Getenv(envListenAddr)
	if listenDefault == "" {
		listenDefault = defaultListenAddr
	}
	workspaceDefault := os.Getenv(envWorkspaceName)
	if workspaceDefault == "" {
		workspaceDefault = defaultWorkspaceName
	}
	dbDefault := os.Getenv(envDBPath)

	var (
		listenAddr    string
		workspaceName string
		dbPath        string
	)
	flag.StringVar(&listenAddr, "listen", listenDefault, "HTTP listen address (env LISTEN_ADDR)")
	flag.StringVar(&workspaceName, "workspace", workspaceDefault, "mock workspace display name (env MOCK_SLACK_WORKSPACE)")
	flag.StringVar(&dbPath, "db", dbDefault, "optional SQLite database path for persistence (env MOCK_SLACK_DB_PATH)")
	flag.Parse()

	srv, err := NewServerWithDB(workspaceName, dbPath, logger)
	if err != nil {
		logger.Error("mock-slack init failed", "err", err)
		return exitFailure
	}
	defer func() {
		if closeErr := srv.Close(); closeErr != nil {
			logger.Error("mock-slack close store", "err", closeErr)
		}
	}()
	httpSrv := &http.Server{
		Addr:              listenAddr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: httpReadHeaderTimeout,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), httpShutdownTimeout)
		defer cancel()
		_ = httpSrv.Shutdown(shutdownCtx)
	}()

	logger.Info("mock-slack listening", "addr", listenAddr, "workspace", workspaceName, "teamID", defaultWorkspaceID, "botUserID", botUserID, "dbPath", dbPath)
	if err := httpSrv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		logger.Error("mock-slack server exited", "err", err)
		return exitFailure
	}
	return 0
}
