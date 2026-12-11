package main

import (
	"regexp"
	"strings"
	"testing"

	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/lib"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

var (
	// A public user key and a user seed, as nkeys writes them: the prefix
	// and unpadded base32.
	loggedPublicUserKey = regexp.MustCompile(`\bU[A-Z2-7]{55}\b`)
	loggedUserSeed      = regexp.MustCompile(`\bSU[A-Z2-7]{56}\b`)
)

// A profile worker's config gets a user key pair with its seed: it signs,
// and the signature verifies with the public half the function returns for
// the log. Each call makes another key.
func TestWithProfileBusKeyGivesTheConfigANewUserKeyPair(t *testing.T) {
	cfg, public, err := withProfileBusKey(workeradapter.Config{})
	if err != nil {
		t.Fatalf("withProfileBusKey: %v", err)
	}
	if cfg.BusKey == nil {
		t.Fatal("the config has no bus key")
	}
	if !nkeys.IsValidPublicUserKey(public) {
		t.Errorf("the returned key %q is not a public user key", public)
	}
	if got, err := cfg.BusKey.PublicKey(); err != nil || got != public {
		t.Errorf("the config's key pair has the public key %q (err %v), want the returned %q", got, err, public)
	}
	nonce := []byte("nonce-from-the-server")
	sig, err := cfg.BusKey.Sign(nonce)
	if err != nil {
		t.Fatalf("the config's key pair does not sign: %v", err)
	}
	verifier, err := nkeys.FromPublicKey(public)
	if err != nil {
		t.Fatalf("FromPublicKey: %v", err)
	}
	if err := verifier.Verify(nonce, sig); err != nil {
		t.Errorf("the signature does not verify with the returned public key: %v", err)
	}

	again, other, err := withProfileBusKey(workeradapter.Config{})
	if err != nil {
		t.Fatalf("withProfileBusKey, a second call: %v", err)
	}
	if other == public || again.BusKey == nil {
		t.Errorf("a second call gave the key %q (the first: %q), want a new key", other, public)
	}
}

// run() makes the key for a profile worker and for no other mode, and its
// log line has the public half: no line of the worker's output holds a seed.
func TestRunMakesABusKeyForAProfileWorkerOnly(t *testing.T) {
	harness := []string{
		lib.EnvHarness + "=antigravity", lib.EnvHarnessUnisolated + "=" + lib.HarnessUnisolatedAllow, "A2A_HARNESS_PATH=/bin/true",
		"A2A_CAPABILITY_REQUIRED=false", "PROFILE=p", "NATS_URL=nats://127.0.0.1:1",
	}

	_, profile := runChild(t, "", append(harness, lib.EnvProfileWorker+"=true", "A2A_WORKDIR="+t.TempDir())...)
	if !strings.Contains(profile, profileBusKeyLogMessage) || !loggedPublicUserKey.MatchString(profile) {
		t.Errorf("a profile worker's output has no line with its public bus key: %q", profile)
	}
	if loggedUserSeed.MatchString(profile) {
		t.Error("a profile worker's output holds a user seed")
	}

	_, session := runChild(t, "", append(harness, "TASK_ID=task-wiring", "A2A_WORKDIR="+t.TempDir())...)
	if strings.Contains(session, profileBusKeyLogMessage) {
		t.Errorf("a session worker made a bus key: %q", session)
	}
}
