package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// provisionedCapBucket is the bucket's config as the provision Job creates it.
func provisionedCapBucket() jetstream.StreamConfig {
	return jetstream.StreamConfig{
		Name: capability.Stream, Subjects: []string{capability.SubjectPrefix + ">"},
		DenyDelete: true, Discard: jetstream.DiscardNew, MaxMsgsPerSubject: 1, MaxBytes: capBucketMinBytes,
	}
}

func TestTheCapBucketsProvisionedSettings(t *testing.T) {
	if d := capBucketDrift(provisionedCapBucket()); d != nil {
		t.Fatalf("the provisioned config drifted on %v", d)
	}
	for want, mutate := range map[string]func(*jetstream.StreamConfig){
		"deny_delete":          func(c *jetstream.StreamConfig) { c.DenyDelete = false },
		"discard":              func(c *jetstream.StreamConfig) { c.Discard = jetstream.DiscardOld },
		"subjects":             func(c *jetstream.StreamConfig) { c.Subjects = append(c.Subjects, "other.>") },
		"max_msgs_per_subject": func(c *jetstream.StreamConfig) { c.MaxMsgsPerSubject = 2 },
		"max_bytes":            func(c *jetstream.StreamConfig) { c.MaxBytes = 1 << 20 },
		"subject_transform": func(c *jetstream.StreamConfig) {
			c.SubjectTransform = &jetstream.SubjectTransformConfig{Source: "$KV.cap.hop.*.*", Destination: "$KV.cap.root.{{wildcard(2)}}"}
		},
		"republish": func(c *jetstream.StreamConfig) { c.RePublish = &jetstream.RePublish{Source: ">", Destination: "x.>"} },
		"sources":   func(c *jetstream.StreamConfig) { c.Sources = []*jetstream.StreamSource{{Name: "TASKS"}} },
		"mirror":    func(c *jetstream.StreamConfig) { c.Mirror = &jetstream.StreamSource{Name: "TASKS"} },
		"sealed":    func(c *jetstream.StreamConfig) { c.Sealed = true },
	} {
		c := provisionedCapBucket()
		mutate(&c)
		if d := capBucketDrift(c); !slices.Equal(d, []string{want}) {
			t.Errorf("%s: drift %v, want [%s]", want, d, want)
		}
	}
	c := provisionedCapBucket()
	c.MaxBytes = -1
	if d := capBucketDrift(c); d != nil {
		t.Errorf("no byte limit drifted on %v", d)
	}
}

// okStore answers every read.
type okStore struct{}

func (okStore) GetRevision(context.Context, string, uint64) ([]byte, error) { return []byte("{}"), nil }

// TestTheConfigCheckRefusesWhileTheBucketHasDrifted drives the check against a
// real server: a source added to the bucket makes every read refused and
// readiness false, and taking it away brings both back.
func TestTheConfigCheckRefusesWhileTheBucketHasDrifted(t *testing.T) {
	srv := startVerifierTestServer(t, &natsserver.Options{
		Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
	})
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: capability.Bucket, History: 1, MaxBytes: capBucketMinBytes}); err != nil {
		t.Fatal(err)
	}
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	guard := &driftGuard{}
	store := guardedStore{Store: okStore{}, guard: guard}
	var serving atomic.Bool
	serving.Store(true)
	mux := readyMux(nc, &serving, guard)

	guard.check(ctx, log, js)
	if _, err := store.GetRevision(ctx, "root.k", 1); err != nil {
		t.Fatalf("a provisioned bucket refused a read: %v", err)
	}
	if code := probe(mux, "/readyz"); code != http.StatusOK {
		t.Fatalf("/readyz = %d on a provisioned bucket", code)
	}

	edit := func(f func(*jetstream.StreamConfig)) {
		s, err := js.Stream(ctx, capability.Stream)
		if err != nil {
			t.Fatal(err)
		}
		cfg := s.CachedInfo().Config
		f(&cfg)
		if _, err := js.UpdateStream(ctx, cfg); err != nil {
			t.Fatal(err)
		}
	}
	edit(func(c *jetstream.StreamConfig) { c.Sources = []*jetstream.StreamSource{{Name: "TASKS"}} })
	guard.check(ctx, log, js)
	if _, err := store.GetRevision(ctx, "root.k", 1); !errors.Is(err, capability.ErrBucketDrifted) {
		t.Fatalf("a drifted bucket's read returned %v, want ErrBucketDrifted", err)
	}
	if code := probe(mux, "/readyz"); code != http.StatusServiceUnavailable {
		t.Fatalf("/readyz = %d on a drifted bucket, want 503", code)
	}

	edit(func(c *jetstream.StreamConfig) { c.Sources = nil })
	guard.check(ctx, log, js)
	if _, err := store.GetRevision(ctx, "root.k", 1); err != nil {
		t.Fatalf("the bucket put back still refused a read: %v", err)
	}
	if code := probe(mux, "/readyz"); code != http.StatusOK {
		t.Fatalf("/readyz = %d once the bucket was put back", code)
	}

	// A check that cannot read the config keeps the verdict it had.
	guard.drifted.Store(true)
	nc.Close()
	guard.check(ctx, log, js)
	if !guard.drifted.Load() {
		t.Fatal("a failed read cleared the drift verdict")
	}
}
