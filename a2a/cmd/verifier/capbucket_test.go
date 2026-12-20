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
// real server: a subject transform added to the bucket makes every read
// refused and readiness false; taking it away brings both back, except for the
// entries written while it was there.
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
	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: capability.Bucket, History: 1, MaxBytes: capBucketMinBytes}); err != nil {
		t.Fatal(err)
	}
	write := func(key string) uint64 {
		ack, err := js.Publish(ctx, capability.Subject(key), []byte("{}"))
		if err != nil {
			t.Fatal(err)
		}
		return ack.Sequence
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
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	guard := &driftGuard{}
	store := guardedStore{Store: okStore{}, guard: guard}
	var serving atomic.Bool
	serving.Store(true)
	mux := readyMux(nc, &serving, guard, nil)
	read := func(rev uint64) error { _, err := store.GetRevision(ctx, "root.k", rev); return err }

	before := write("root.before")
	guard.check(ctx, log, js)
	if err := read(before); err != nil {
		t.Fatalf("a provisioned bucket refused a read: %v", err)
	}
	if code := probe(mux, "/readyz"); code != http.StatusOK {
		t.Fatalf("/readyz = %d on a provisioned bucket", code)
	}

	// Written between the last clean check and the one that finds drift.
	edit(func(c *jetstream.StreamConfig) {
		c.SubjectTransform = &jetstream.SubjectTransformConfig{Source: "$KV.cap.hop.*.*", Destination: "$KV.cap.root.{{wildcard(2)}}"}
	})
	early := write("hop.p.early")
	guard.check(ctx, log, js)
	late := write("hop.p.late")
	if err := read(before); !errors.Is(err, capability.ErrBucketDrifted) {
		t.Fatalf("a drifted bucket's read returned %v, want ErrBucketDrifted", err)
	}
	if code := probe(mux, "/readyz"); code != http.StatusServiceUnavailable {
		t.Fatalf("/readyz = %d on a drifted bucket, want 503", code)
	}

	edit(func(c *jetstream.StreamConfig) { c.SubjectTransform = nil })
	guard.check(ctx, log, js)
	after := write("root.after")
	if code := probe(mux, "/readyz"); code != http.StatusOK {
		t.Fatalf("/readyz = %d once the bucket was put back", code)
	}
	for name, rev := range map[string]uint64{"before the drift": before, "after it": after} {
		if err := read(rev); err != nil {
			t.Errorf("an entry written %s was refused: %v", name, err)
		}
	}
	for name, rev := range map[string]uint64{"before the check found the drift": early, "while it held": late} {
		if err := read(rev); !errors.Is(err, capability.ErrBucketDrifted) {
			t.Errorf("an entry written %s read back with %v, want ErrBucketDrifted", name, err)
		}
	}

	// A check that cannot read the config keeps the verdict it had.
	guard.observe(true, 0, time.Time{})
	nc.Close()
	guard.check(ctx, log, js)
	if !guard.isDrifted() {
		t.Fatal("a failed read cleared the drift verdict")
	}
}

// Drift seen at the first check has no clean sequence before it, so every
// revision up to the recovery is refused afterwards.
func TestDriftAtTheFirstCheckCoversEveryEarlierRevision(t *testing.T) {
	g := &driftGuard{}
	g.observe(true, 40, time.Time{})
	g.observe(false, 50, time.Time{})
	for _, rev := range []uint64{1, 40, 50} {
		if !g.refuses(rev) {
			t.Errorf("revision %d was not refused", rev)
		}
	}
	if g.refuses(51) {
		t.Error("revision 51, written after the recovery, was refused")
	}
}

// Until a check has read the bucket's config, every read is refused and
// readiness is false, however many checks fail to read it first.
func TestTheGuardRefusesUntilAConfigCheckHasReadTheBucket(t *testing.T) {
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
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	guard := &driftGuard{}
	store := guardedStore{Store: okStore{}, guard: guard}
	var serving atomic.Bool
	serving.Store(true)
	mux := readyMux(nc, &serving, guard, nil)
	refused := func(when string) {
		t.Helper()
		if _, err := store.GetRevision(ctx, "root.k", 1); !errors.Is(err, capability.ErrBucketDrifted) {
			t.Errorf("%s: a read returned %v, want ErrBucketDrifted", when, err)
		}
		if code := probe(mux, "/readyz"); code != http.StatusServiceUnavailable {
			t.Errorf("%s: /readyz = %d, want 503", when, code)
		}
	}

	refused("before any check")
	// No bucket yet: the check can't read its config.
	guard.check(ctx, log, js)
	refused("after a check that could not read the config")

	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: capability.Bucket, History: 1, MaxBytes: capBucketMinBytes}); err != nil {
		t.Fatal(err)
	}
	guard.check(ctx, log, js)
	if _, err := store.GetRevision(ctx, "root.k", 1); err != nil {
		t.Errorf("after a clean check, a read returned %v", err)
	}
	if code := probe(mux, "/readyz"); code != http.StatusOK {
		t.Errorf("after a clean check, /readyz = %d", code)
	}
}

// The verifier subscribes only once a check has read the bucket's config:
// checkFirst keeps checking until one does, and gives up only when the bus
// connection ends for good or the verifier is stopped.
func TestTheFirstConfigCheckIsRetriedUntilItReadsTheBucket(t *testing.T) {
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
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	const interval = 50 * time.Millisecond

	// Stopped, or the bus gone for good, while the config can't be read.
	stopped, stop := context.WithCancel(ctx)
	stop()
	if err := (&driftGuard{}).checkFirst(stopped, log, js, nil, interval); !errors.Is(err, context.Canceled) {
		t.Errorf("checkFirst on a stopped verifier returned %v, want context.Canceled", err)
	}
	closed := make(chan struct{})
	close(closed)
	if err := (&driftGuard{}).checkFirst(ctx, log, js, closed, interval); !errors.Is(err, errBusClosed) {
		t.Errorf("checkFirst on a closed bus returned %v, want errBusClosed", err)
	}

	// No bucket yet: it keeps checking, and returns once one reads it.
	guard := &driftGuard{}
	done := make(chan error, 1)
	go func() { done <- guard.checkFirst(ctx, log, js, nil, interval) }()
	select {
	case err := <-done:
		t.Fatalf("checkFirst returned %v before the bucket existed", err)
	case <-time.After(5 * interval):
	}
	if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: capability.Bucket, History: 1, MaxBytes: capBucketMinBytes}); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		if err != nil || !guard.isChecked() {
			t.Fatalf("checkFirst returned %v with checked=%v once the bucket existed", err, guard.isChecked())
		}
	case <-ctx.Done():
		t.Fatal("checkFirst never returned once the bucket existed")
	}
}

// The record's sequences belong to one bucket. A recreated bucket, seen by a
// creation time that changed or a last sequence below the last clean one,
// starts the record again: earlier windows go, and drift found in it covers
// it from revision 1.
func TestARecreatedBucketStartsTheDriftRecordAgain(t *testing.T) {
	t1, t2 := time.Unix(1000, 0), time.Unix(2000, 0)
	for name, created := range map[string][2]time.Time{"by its creation time": {t1, t2}, "by its sequence alone": {}} {
		// Clean at 1000; recreated with drift and 50 entries written; put back at 60.
		g := &driftGuard{}
		g.observe(false, 1000, created[0])
		g.observe(true, 50, created[1])
		g.observe(false, 60, created[1])
		for _, rev := range []uint64{1, 50, 60} {
			if !g.refuses(rev) {
				t.Errorf("%s: revision %d, written in the recreated bucket under drift, was served", name, rev)
			}
		}
		if g.refuses(61) {
			t.Errorf("%s: revision 61, written after the recovery, was refused", name)
		}
	}

	// Drift still open when the bucket is recreated: the new bucket's window
	// starts at revision 1, not after the old bucket's last clean sequence.
	g := &driftGuard{}
	g.observe(false, 399, t1)
	g.observe(true, 450, t1)
	g.observe(true, 50, t2)
	g.observe(false, 60, t2)
	for _, rev := range []uint64{1, 50, 60} {
		if !g.refuses(rev) {
			t.Errorf("revision %d, written in a bucket recreated while drift was open, was served", rev)
		}
	}
	if g.refuses(61) {
		t.Error("revision 61, written after the recovery in the recreated bucket, was refused")
	}

	// A window from the old bucket doesn't refuse the new bucket's entries.
	g = &driftGuard{}
	g.observe(false, 399, t1)
	g.observe(true, 450, t1)
	g.observe(false, 600, t1)
	if !g.refuses(400) {
		t.Fatal("the old bucket's window [400, 600] was not recorded")
	}
	g.observe(false, 10, t2)
	for _, rev := range []uint64{5, 400, 600} {
		if g.refuses(rev) {
			t.Errorf("revision %d in the clean recreated bucket was refused by the old bucket's window", rev)
		}
	}
}

// Against a real server: a bucket deleted and recreated with drift, whose new
// entries pass the old bucket's last clean sequence before the next check,
// is seen as new by its creation time, so its entries stay refused once the
// settings are back.
func TestTheConfigCheckSeesARecreatedBucket(t *testing.T) {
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
	create := func() {
		t.Helper()
		if _, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: capability.Bucket, History: 1, MaxBytes: capBucketMinBytes}); err != nil {
			t.Fatal(err)
		}
	}
	write := func(key string) uint64 {
		t.Helper()
		ack, err := js.Publish(ctx, capability.Subject(key), []byte("{}"))
		if err != nil {
			t.Fatal(err)
		}
		return ack.Sequence
	}
	edit := func(f func(*jetstream.StreamConfig)) {
		t.Helper()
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
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	guard := &driftGuard{}

	create()
	for _, k := range []string{"root.a", "root.b", "root.c"} {
		write(k)
	}
	guard.check(ctx, log, js)

	// Created times are second-granular on some paths; make sure the new
	// bucket's differs.
	time.Sleep(1100 * time.Millisecond)
	if err := js.DeleteKeyValue(ctx, capability.Bucket); err != nil {
		t.Fatal(err)
	}
	create()
	edit(func(c *jetstream.StreamConfig) {
		c.SubjectTransform = &jetstream.SubjectTransformConfig{Source: "$KV.cap.hop.*.*", Destination: "$KV.cap.root.{{wildcard(2)}}"}
	})
	var revs []uint64
	for _, k := range []string{"hop.p.1", "hop.p.2", "hop.p.3", "hop.p.4", "hop.p.5"} {
		revs = append(revs, write(k))
	}
	guard.check(ctx, log, js)
	edit(func(c *jetstream.StreamConfig) { c.SubjectTransform = nil })
	guard.check(ctx, log, js)
	if guard.isDrifted() {
		t.Fatal("the guard still reads drifted once the settings were back")
	}
	for _, rev := range revs {
		if !guard.refuses(rev) {
			t.Errorf("revision %d, written in the recreated bucket under drift, is served", rev)
		}
	}
}
