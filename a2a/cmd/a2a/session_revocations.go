package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"syscall"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/sessionrevoke"
)

// natsURLEnv names the bus address the revocation process dials, as every
// bus client reads it.
const natsURLEnv = "NATS_URL"

// runSessionRevocations is `a2a session-revocations`: the broker pod's
// revocation process (a2a/sessionrevoke). start-services.sh runs it inside
// the credential-proxy container when session credentials are on; it
// subscribes to session turn ends through the auth callout with the pod's
// projected bus token and answers credential_proxy.py's SessionTurnGate on a
// unix socket.
//
// -session (on by default) and -task (off by default) choose the subjects:
// start-services.sh passes -task where the broker verifies task credentials,
// and -session=false where it verifies no session credential.
//
// Environment: NATS_URL (required), NATS_CA_FILE, A2A_BUS_TOKEN_FILE
// (default lib.BusTokenPath) and A2A_TASK_CREDENTIAL_MAX_LIFETIME, the
// lifetime ceiling the broker holds a session credential to.
func runSessionRevocations(args []string) error {
	fs := flag.NewFlagSet("session-revocations", flag.ContinueOnError)
	socket := fs.String("socket", sessionrevoke.DefaultSocketPath, "the check API's unix socket")
	session := fs.Bool("session", true, "subscribe to session turn ends and answer the session check")
	task := fs.Bool("task", false, "subscribe to task credential ends and answer the task check")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 0 {
		return fmt.Errorf("session-revocations: unexpected arguments %q", fs.Args())
	}
	if !*session && !*task {
		return fmt.Errorf("session-revocations: -session and -task are both off")
	}
	url := os.Getenv(natsURLEnv)
	if url == "" {
		return fmt.Errorf("session-revocations: %s is not set", natsURLEnv)
	}
	// Unusable is an error rather than the default: a ceiling someone set
	// and got wrong is not the default ceiling.
	maxLifetime, err := sessionrevoke.ParseMaxLifetime(os.Getenv(sessionrevoke.EnvMaxLifetime))
	if err != nil {
		return fmt.Errorf("session-revocations: %w", err)
	}
	tokenFile := os.Getenv(lib.EnvBusTokenFile)
	if tokenFile == "" {
		tokenFile = lib.BusTokenPath
	}
	tokenOpts, err := lib.KSATokenNATSOptions(tokenFile, sessionrevoke.InboxOwner())
	if err != nil {
		return fmt.Errorf("session-revocations: %w", err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	return sessionrevoke.Run(ctx, sessionrevoke.Config{
		URL:         url,
		Socket:      *socket,
		MaxLifetime: maxLifetime,
		NATSOptions: append(tokenOpts, lib.TLSOptions()...),
		Log:         slog.New(slog.NewJSONHandler(os.Stderr, nil)),
		SkipSession: !*session,
		SkipTask:    !*task,
	})
}
