package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	natsserver "github.com/nats-io/nats-server/v2/server"
)

// A key list that does not parse stops the verifier before it binds
// anything, rather than starting with no keys and refusing every signed
// entry as if the gateway had signed it wrongly. The bus is up and has no
// capability bucket, so a run() that got past the list would wait on the
// bind instead of returning.
func TestRunRefusesToStartOnAKeyListThatDoesNotParse(t *testing.T) {
	srv := startVerifierTestServer(t, &natsserver.Options{
		Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		JetStream: true, StoreDir: t.TempDir(), Authorization: "verifier-token",
	})
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte("verifier-token"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(lib.EnvBusTokenFile, tokenFile)
	t.Setenv("NATS_URL", srv.ClientURL())
	t.Setenv("A2A_CAP_SIGNING_PUBLIC_KEYS", "not-a-key")

	exit := make(chan int, 1)
	go func() { exit <- run() }()
	select {
	case code := <-exit:
		if code != 1 {
			t.Fatalf("run() = %d, want 1", code)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("run() started on a key list that does not parse")
	}
}
