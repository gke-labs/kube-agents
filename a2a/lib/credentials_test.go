package lib

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"
)

// tokenServer starts a server that accepts exactly one bearer token, on the
// given port (-1 for random). The deployment's real server delegates this
// decision to the auth callout; for the client option under test the two are
// the same thing — a CONNECT carrying a token the server accepts or not.
func tokenServer(t *testing.T, port int, token string) *natsserver.Server {
	t.Helper()
	return runJetStreamServer(t, port, t.TempDir(), func(o *natsserver.Options) {
		o.Authorization = token
	})
}

func writeToken(t *testing.T, path, token string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(token+"\n"), 0o600); err != nil {
		t.Fatalf("writing the token file: %v", err)
	}
}

func TestWithKSATokenPresentsTheFileAndPinsTheInbox(t *testing.T) {
	s := tokenServer(t, -1, "tok-a")
	t.Cleanup(s.Shutdown)
	path := filepath.Join(t.TempDir(), "token")
	writeToken(t, path, "tok-a")

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	c, err := Connect(ctx, clientURL(s), WithKSAToken(path, "chat-otter-1a2b"))
	if err != nil {
		t.Fatalf("Connect with the token file: %v", err)
	}
	defer c.Close()

	// The inbox prefix is the half of the option that fails silently when
	// missing: replies go to a subject the caller's grants do not cover and
	// every request times out. Assert it from the connection itself.
	if inbox := c.nc.NewRespInbox(); !strings.HasPrefix(inbox, "_INBOX.chat-otter-1a2b.") {
		t.Errorf("reply inbox = %q, want the owner's _INBOX.chat-otter-1a2b. prefix", inbox)
	}
}

// The deployment spec's MUST for a long-lived client: re-read the token file
// on reconnect rather than caching the first read, because the projected
// token rotates and a bus restart is a routine operation. A client that
// cached "tok-a" can never rejoin a server that now wants "tok-b".
func TestWithKSATokenRereadsTheFileOnReconnect(t *testing.T) {
	s1 := tokenServer(t, -1, "tok-a")
	port := serverPort(s1)
	path := filepath.Join(t.TempDir(), "token")
	writeToken(t, path, "tok-a")

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	c, err := Connect(ctx, clientURL(s1), WithKSAToken(path, "chat-otter-1a2b"))
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer c.Close()

	// Rotate the file, then take the server away and bring back one that
	// only knows the rotated value.
	writeToken(t, path, "tok-b")
	s1.Shutdown()
	s1.WaitForShutdown()
	s2 := tokenServer(t, port, "tok-b")
	t.Cleanup(s2.Shutdown)

	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		if c.nc.Status() == nats.CONNECTED {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("never reconnected with the rotated token; status %v, last error %v", c.nc.Status(), c.nc.LastError())
}

// A missing file is a misconfiguration the caller should hear about at the
// first connect, not as an Authorization Violation that reads like the bus
// refusing a legitimate identity.
func TestWithKSATokenNamesAMissingFileAtConnect(t *testing.T) {
	s := tokenServer(t, -1, "tok-a")
	t.Cleanup(s.Shutdown)

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_, err := Connect(ctx, clientURL(s), WithKSAToken(filepath.Join(t.TempDir(), "absent"), "chat-otter-1a2b"))
	if err == nil {
		t.Fatal("Connect succeeded with no token file")
	}
	if !strings.Contains(err.Error(), "absent") {
		t.Errorf("error does not name the file: %v", err)
	}
}

// An empty owner would fall back to nats.go's default _INBOX.<nuid>, which no
// per-principal grant covers — the hang the option exists to prevent. Refuse
// it where it can be named.
func TestWithKSATokenRefusesAnEmptyInboxOwner(t *testing.T) {
	s := tokenServer(t, -1, "tok-a")
	t.Cleanup(s.Shutdown)
	path := filepath.Join(t.TempDir(), "token")
	writeToken(t, path, "tok-a")

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := Connect(ctx, clientURL(s), WithKSAToken(path, "")); err == nil {
		t.Fatal("Connect accepted an empty inbox owner")
	}
	if _, err := Connect(ctx, clientURL(s), WithKSAToken(path, "has.a.dot")); err == nil {
		t.Fatal("Connect accepted an inbox owner that is not a single subject token")
	}
}

func newWorkerKey(t *testing.T) (nkeys.KeyPair, string) {
	t.Helper()
	kp, err := nkeys.CreateUser()
	if err != nil {
		t.Fatalf("CreateUser: %v", err)
	}
	public, err := kp.PublicKey()
	if err != nil {
		t.Fatalf("PublicKey: %v", err)
	}
	return kp, public
}

// The option carries the key pair's public key, and its signature callback
// signs the nonce it is given with that key: the signature verifies with the
// public key alone, which is all the bus holds.
func TestWorkerKeyNATSOptionPresentsThePublicKeyAndSignsTheNonce(t *testing.T) {
	kp, public := newWorkerKey(t)
	opt, err := WorkerKeyNATSOption(kp)
	if err != nil {
		t.Fatalf("WorkerKeyNATSOption: %v", err)
	}
	var o nats.Options
	if err := opt(&o); err != nil {
		t.Fatalf("applying the option: %v", err)
	}
	if o.Nkey != public {
		t.Errorf("the option's key = %q, want the key pair's public key %q", o.Nkey, public)
	}
	if o.SignatureCB == nil {
		t.Fatal("the option sets no signature callback")
	}
	nonce := []byte("nonce-from-the-server")
	sig, err := o.SignatureCB(nonce)
	if err != nil {
		t.Fatalf("signing the nonce: %v", err)
	}
	verifier, err := nkeys.FromPublicKey(o.Nkey)
	if err != nil {
		t.Fatalf("FromPublicKey: %v", err)
	}
	if err := verifier.Verify(nonce, sig); err != nil {
		t.Errorf("the signature does not verify with the public key: %v", err)
	}
	if err := verifier.Verify([]byte("another-nonce"), sig); err == nil {
		t.Error("the signature verifies for a nonce it was not made for")
	}
}

// A server that admits one nkey user and no other admits a client with the
// option for that key, and refuses a client with the option for another key.
func TestWorkerKeyNATSOptionConnectsToAServerThatAdmitsOnlyThatKey(t *testing.T) {
	kp, public := newWorkerKey(t)
	s := runJetStreamServer(t, -1, t.TempDir(), func(o *natsserver.Options) {
		o.Nkeys = []*natsserver.NkeyUser{{Nkey: public}}
	})
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	opt, err := WorkerKeyNATSOption(kp)
	if err != nil {
		t.Fatalf("WorkerKeyNATSOption: %v", err)
	}
	c, err := Connect(ctx, clientURL(s), WithNATSOptions(opt))
	if err != nil {
		t.Fatalf("Connect with the server's key: %v", err)
	}
	c.Close()

	other, _ := newWorkerKey(t)
	otherOpt, err := WorkerKeyNATSOption(other)
	if err != nil {
		t.Fatalf("WorkerKeyNATSOption: %v", err)
	}
	if c, err := Connect(ctx, clientURL(s), WithNATSOptions(otherOpt)); err == nil {
		c.Close()
		t.Fatal("Connect succeeded with a key the server does not admit")
	}
}

// The option builders that the dispatcher, the gateway, the verifier and a
// session worker share present no key: the options they return set no nkey
// and no signature callback. Only WorkerKeyNATSOption does, and only a profile
// worker gives it (worker-adapter's Config.BusKey). A client with a key can't
// connect to a server that sends no nonce, so the key stays out of them.
func TestTheSharedOptionBuildersPresentNoKey(t *testing.T) {
	path := filepath.Join(t.TempDir(), "token")
	writeToken(t, path, "tok-a")
	ksa, err := KSATokenNATSOptions(path, "chat-otter-1a2b")
	if err != nil {
		t.Fatalf("KSATokenNATSOptions: %v", err)
	}
	task, err := TaskCredentialNATSOptions(path, "a-task-credential", "worker-pod-1", "task-1")
	if err != nil {
		t.Fatalf("TaskCredentialNATSOptions: %v", err)
	}
	for name, opts := range map[string][]nats.Option{
		"KSATokenNATSOptions":       ksa,
		"TaskCredentialNATSOptions": task,
	} {
		var o nats.Options
		for _, opt := range opts {
			if err := opt(&o); err != nil {
				t.Fatalf("%s: applying an option: %v", name, err)
			}
		}
		if o.Nkey != "" || o.SignatureCB != nil {
			t.Errorf("%s presents a key (nkey %q, a signature callback: %v), want none", name, o.Nkey, o.SignatureCB != nil)
		}
	}
}

// What the builder can't make an option of is named when it is built: no key
// pair, and a key pair that is not a user's, which the bus admits none of.
func TestWorkerKeyNATSOptionRefusesWhatIsNotAUserKeyPair(t *testing.T) {
	if _, err := WorkerKeyNATSOption(nil); err == nil {
		t.Error("the builder accepted no key pair")
	}
	account, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	if _, err := WorkerKeyNATSOption(account); err == nil {
		t.Error("the builder accepted an account key pair")
	}
	// A user key pair with no seed: it has the public key and can't sign.
	_, public := newWorkerKey(t)
	publicOnly, err := nkeys.FromPublicKey(public)
	if err != nil {
		t.Fatalf("FromPublicKey: %v", err)
	}
	if _, err := WorkerKeyNATSOption(publicOnly); err == nil {
		t.Error("the builder accepted a key pair that can't sign")
	}
}
