package capability

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
)

// The store's per-read check against what the server can write into the
// bucket from stream config besides a minter's write: a source on the bucket,
// and a republish on another stream. The verifier reads with exactly
// VerifierAPISubjects. Runs on the embedded server, and on a real binary under
// bustest's environment (the bus version tests).

const guardEditor, guardTasker, guardVerifier, guardAdmin = "editor", "tasker", "verifier", "admin"

func guardBus(t *testing.T) string {
	t.Helper()
	list := func(ss ...string) string {
		q := make([]string, len(ss))
		for i, s := range ss {
			q[i] = fmt.Sprintf("%q", s)
		}
		return "[" + strings.Join(q, ", ") + "]"
	}
	inbox := func(u string) string { return "_INBOX." + u + ".>" }
	port := bustest.FreePorts(t, 1)[0]
	conf := fmt.Sprintf(`server_name: guard
host: "127.0.0.1"
port: %d
jetstream { store_dir: %q }
accounts {
  TRUSTED {
    jetstream: enabled
    users: [
      {user: %s, password: p, permissions: {publish: ">", subscribe: ">"}}
      {user: %s, password: p, permissions: {publish: %s, subscribe: %s}}
      {user: %s, password: p, permissions: {publish: ["a2a.tasks.>"], subscribe: %s}}
      {user: %s, password: p, permissions: {publish: %s, subscribe: %s}}
    ]
  }
}
`, port, filepath.Join(t.TempDir(), "js"),
		guardAdmin,
		guardEditor, list("$JS.API.STREAM.INFO."+Stream, "$JS.API.STREAM.UPDATE."+Stream,
			"$JS.API.STREAM.INFO.TASKS", "$JS.API.STREAM.UPDATE.TASKS", inbox(guardEditor)), list(inbox(guardEditor)),
		guardTasker, list(inbox(guardTasker)),
		guardVerifier, list(append(append([]string{}, VerifierAPISubjects...), inbox(guardVerifier))...), list(inbox(guardVerifier)))
	path := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(path, []byte(conf), 0o600); err != nil {
		t.Fatal(err)
	}
	if bin := bustest.Binary(t); bin != "" {
		p, err := bustest.StartProcess(t, bin, path, 10*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(p.Shutdown)
		return p.ClientURL()
	}
	o, err := natsserver.ProcessConfigFile(path)
	if err != nil {
		t.Fatal(err)
	}
	o.NoLog, o.NoSigs = true, true
	s, err := natsserver.NewServer(o)
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	return s.ClientURL()
}

func guardJS(t *testing.T, url, user string) jetstream.JetStream {
	t.Helper()
	nc, err := nats.Connect(url, nats.UserInfo(user, "p"), nats.CustomInboxPrefix("_INBOX."+user))
	if err != nil {
		t.Fatalf("%s connect: %v", user, err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	return js
}

// guardSetup creates TASKS and the bucket as the provision Job does, with
// direct gets on or off, and one minted entry.
func guardSetup(t *testing.T, ctx context.Context, url string, allowDirect bool) (admin jetstream.JetStream, minted Ref) {
	t.Helper()
	admin = guardJS(t, url, guardAdmin)
	if _, err := admin.CreateStream(ctx, jetstream.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := admin.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: Bucket, History: 1, MaxBytes: 256 << 20}); err != nil {
		t.Fatal(err)
	}
	if !allowDirect {
		s, err := admin.Stream(ctx, Stream)
		if err != nil {
			t.Fatal(err)
		}
		cfg := s.CachedInfo().Config
		cfg.AllowDirect = false
		if _, err := admin.UpdateStream(ctx, cfg); err != nil {
			t.Fatal(err)
		}
	}
	ref, err := NewMinter(admin).Mint(ctx, "guard-task", Entry{Tier: TierDeveloperTeam, Scope: "project/P", Delegate: podA})
	if err != nil {
		t.Fatalf("mint: %v", err)
	}
	return admin, ref
}

// lastSeq is the bucket's last sequence, read as the admin.
func lastSeq(t *testing.T, ctx context.Context, admin jetstream.JetStream, after uint64) uint64 {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		s, err := admin.Stream(ctx, Stream)
		if err != nil {
			t.Fatal(err)
		}
		if seq := s.CachedInfo().State.LastSeq; seq > after {
			return seq
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("nothing landed in %s after sequence %d", Stream, after)
	return 0
}

func readPaths(t *testing.T, f func(t *testing.T, allowDirect bool)) {
	for _, direct := range []bool{true, false} {
		t.Run(fmt.Sprintf("direct=%v", direct), func(t *testing.T) { f(t, direct) })
	}
}

func TestAMintedEntryPassesTheGuard(t *testing.T) {
	readPaths(t, func(t *testing.T, direct bool) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		url := guardBus(t)
		_, ref := guardSetup(t, ctx, url, direct)
		store, err := NewStore(ctx, guardJS(t, url, guardVerifier))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := store.GetRevision(ctx, ref.Key, ref.Revision); err != nil {
			t.Fatalf("a minted entry was refused: %v", err)
		}
	})
}

func TestAnEntrySourcedIntoTheBucketIsRefused(t *testing.T) {
	readPaths(t, func(t *testing.T, direct bool) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		url := guardBus(t)
		admin, ref := guardSetup(t, ctx, url, direct)

		editor := guardJS(t, url, guardEditor)
		s, err := editor.Stream(ctx, Stream)
		if err != nil {
			t.Fatal(err)
		}
		cfg := s.CachedInfo().Config
		cfg.Sources = []*jetstream.StreamSource{{
			Name:              "TASKS",
			SubjectTransforms: []jetstream.SubjectTransformConfig{{Source: "a2a.tasks.>", Destination: SubjectPrefix + ">"}},
		}}
		if _, err := editor.UpdateStream(ctx, cfg); err != nil {
			t.Fatalf("the editor's update was refused, so this test proves nothing: %v", err)
		}
		if err := guardJS(t, url, guardTasker).Conn().Publish("a2a.tasks.sourced", []byte(`{"tier":"developer-team"}`)); err != nil {
			t.Fatal(err)
		}
		seq := lastSeq(t, ctx, admin, ref.Revision)

		store, err := NewStore(ctx, guardJS(t, url, guardVerifier))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := store.GetRevision(ctx, "sourced", seq); !errors.Is(err, ErrNotMinted) {
			t.Fatalf("a sourced entry read back with err=%v, want ErrNotMinted", err)
		}
	})
}

func TestAnEntryRepublishedIntoTheBucketIsRefused(t *testing.T) {
	readPaths(t, func(t *testing.T, direct bool) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		url := guardBus(t)
		admin, ref := guardSetup(t, ctx, url, direct)

		editor := guardJS(t, url, guardEditor)
		s, err := editor.Stream(ctx, "TASKS")
		if err != nil {
			t.Fatal(err)
		}
		cfg := s.CachedInfo().Config
		cfg.RePublish = &jetstream.RePublish{Source: "a2a.tasks.>", Destination: SubjectPrefix + ">"}
		if _, err := editor.UpdateStream(ctx, cfg); err != nil {
			t.Fatalf("the editor's update was refused, so this test proves nothing: %v", err)
		}
		if err := guardJS(t, url, guardTasker).Conn().Publish("a2a.tasks.republished", []byte(`{"tier":"developer-team"}`)); err != nil {
			t.Fatal(err)
		}
		seq := lastSeq(t, ctx, admin, ref.Revision)

		store, err := NewStore(ctx, guardJS(t, url, guardVerifier))
		if err != nil {
			t.Fatal(err)
		}
		_, err = store.GetRevision(ctx, "republished", seq)
		if !errors.Is(err, ErrNotMinted) && !errors.Is(err, ErrNotFound) {
			t.Fatalf("a republished entry read back with err=%v, want it refused", err)
		}
	})
}

func TestTheGuardRefusesEveryHeaderAMinterDoesNotWrite(t *testing.T) {
	const key, rev = "root.k", 7
	base := func() nats.Header {
		return nats.Header{
			jetstream.StreamHeader:   {Stream},
			jetstream.SubjectHeader:  {Subject(key)},
			jetstream.SequenceHeader: {"7"},
			jetstream.TimeStampHeaer: {"2026-12-10T00:00:00Z"},
			MintedHeaders[0]:         {"0"},
		}
	}
	if err := checkMinted(&jetstream.RawStreamMsg{Header: base()}, key, rev); err != nil {
		t.Fatalf("a minted entry's headers were refused: %v", err)
	}
	if err := checkMinted(&jetstream.RawStreamMsg{}, key, rev); err != nil {
		t.Fatalf("an entry with no headers (a stream get of a header-less write) was refused: %v", err)
	}
	for name, mutate := range map[string]func(h nats.Header){
		"a source's stamp":            func(h nats.Header) { h["Nats-Stream-Source"] = []string{"TASKS 1"} },
		"a republish's last sequence": func(h nats.Header) { h["Nats-Last-Sequence"] = []string{"0"} },
		"a second stream":             func(h nats.Header) { h[jetstream.StreamHeader] = []string{"TASKS", Stream} },
		"another stream":              func(h nats.Header) { h[jetstream.StreamHeader] = []string{"TASKS"} },
		"a second subject":            func(h nats.Header) { h[jetstream.SubjectHeader] = []string{"a2a.tasks.x", Subject(key)} },
		"another key's subject":       func(h nats.Header) { h[jetstream.SubjectHeader] = []string{Subject("root.other")} },
		"another sequence":            func(h nats.Header) { h[jetstream.SequenceHeader] = []string{"8"} },
		"a second time stamp":         func(h nats.Header) { h[jetstream.TimeStampHeaer] = []string{"a", "b"} },
		"a minter header twice":       func(h nats.Header) { h[MintedHeaders[0]] = []string{"0", "0"} },
		"a publisher's own header":    func(h nats.Header) { h["X-Anything"] = []string{"1"} },
		"a server name, respelled":    func(h nats.Header) { h["nats-stream-source"] = []string{"TASKS 1"} },
	} {
		h := base()
		mutate(h)
		if err := checkMinted(&jetstream.RawStreamMsg{Header: h}, key, rev); !errors.Is(err, ErrNotMinted) {
			t.Errorf("%s: err=%v, want ErrNotMinted", name, err)
		}
	}
}

// fakeErrStore answers every read with one error.
type fakeErrStore struct{ err error }

func (s fakeErrStore) GetRevision(context.Context, string, uint64) ([]byte, error) { return nil, s.err }

func TestARefusedReadIsARefusalNotAStoreError(t *testing.T) {
	for _, err := range []error{ErrNotMinted, fmt.Errorf("%w: header %q", ErrNotMinted, "X"), ErrBucketDrifted} {
		r := &Resolver{Store: fakeErrStore{err: err}}
		_, got := r.fetch(context.Background(), Ref{Key: "root.k", Revision: 1})
		var refusal *Refusal
		if !errors.As(got, &refusal) {
			t.Errorf("store error %v: fetch returned %v, want a *Refusal", err, got)
		}
	}
}
