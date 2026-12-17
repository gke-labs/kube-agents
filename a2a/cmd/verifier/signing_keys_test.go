package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/capability"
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

// The hand-off from run() to the resolver: a verifier started with the
// gateway's public key in A2A_CAP_SIGNING_PUBLIC_KEYS gets past the walk on
// an entry that key signed, and one started with another key refuses the
// same entry at the walk. If run() parsed the list but never gave it to the
// resolver, the first case would refuse every signed entry.
func TestRunResolvesAnEntryTheListedKeySigned(t *testing.T) {
	for _, tc := range []struct {
		name   string
		listed bool
		both   bool
	}{{"the signing key listed", true, false}, {"another key listed", false, false}, {"both listed, as while a rotation overlaps them", true, true}} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
			defer cancel()
			srv := startVerifierTestServer(t, &natsserver.Options{
				Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
				JetStream: true, StoreDir: t.TempDir(),
			})
			nc, err := nats.Connect(srv.ClientURL())
			if err != nil {
				t.Fatal(err)
			}
			defer nc.Close()
			js, err := jetstream.New(nc)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{
				Bucket: capability.Bucket, History: 1, MaxBytes: capBucketMinBytes,
			}); err != nil {
				t.Fatal(err)
			}

			seedPath, signer := capSigningKey(t)
			_, other := capSigningKey(t)
			listed := other
			if tc.listed {
				listed = signer
			}
			if tc.both {
				listed = other + "," + signer
			}
			const delegate = "chat-aaaa11"
			ref, err := capability.NewMinter(js).WithSigner(capability.SeedFileSigner(seedPath)).Mint(ctx, "signed-task",
				capability.Entry{Tier: capability.TierDeveloperTeam, Scope: "project/P", Delegate: delegate})
			if err != nil {
				t.Fatalf("signed mint: %v", err)
			}

			verifierEnv(t, srv.ClientURL())
			t.Setenv("A2A_CAP_SIGNING_PUBLIC_KEYS", listed)
			exit := make(chan int, 1)
			go func() { exit <- run() }()
			defer assertCleanStopOnSIGTERM(t, exit)

			client, err := capability.NewClient(nc, delegate)
			if err != nil {
				t.Fatal(err)
			}
			client.Timeout = 2 * time.Second
			for {
				err := client.Check(ctx, ref, capability.Verb("get"), capability.Scope("project/P"))
				var refusal *capability.Refusal
				walked := err == nil || (errors.As(err, &refusal) && refusal.Rule != capability.WalkRefused)
				refused := errors.As(err, &refusal) && refusal.Rule == capability.WalkRefused
				switch {
				case walked && tc.listed, refused && !tc.listed:
					return
				case walked:
					t.Fatalf("an entry signed by an unlisted key got past the walk: %v", err)
				case refused && tc.listed:
					t.Fatal("the verifier refused at the walk an entry the listed key signed: " +
						"run() did not hand the key list to the resolver")
				}
				if ctx.Err() != nil {
					t.Fatalf("the verifier never answered: %v", err)
				}
				time.Sleep(200 * time.Millisecond)
			}
		})
	}
}

// capSigningKey writes a fresh cluster nkey seed to a file and returns the
// file's path and the key's public half, as the operator's Secret holds them.
func capSigningKey(t *testing.T) (path, public string) {
	t.Helper()
	kp, err := nkeys.CreateCluster()
	if err != nil {
		t.Fatal(err)
	}
	seed, err := kp.Seed()
	if err != nil {
		t.Fatal(err)
	}
	if public, err = kp.PublicKey(); err != nil {
		t.Fatal(err)
	}
	path = filepath.Join(t.TempDir(), "seed")
	if err := os.WriteFile(path, seed, 0o600); err != nil {
		t.Fatal(err)
	}
	return path, public
}
