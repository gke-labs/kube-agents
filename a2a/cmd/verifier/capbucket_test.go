package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
)

const day = 24 * time.Hour

// capBucketAsProvisioned is the cap bucket's stream as the provision Job's
// `nats kv add cap` creates it (the operator's busmigrate/fresh_streams.json
// capture), with maxAge as its age: 0 for a bucket created before the Job
// gave it one.
func capBucketAsProvisioned(maxAge time.Duration) jetstream.StreamConfig {
	return jetstream.StreamConfig{
		Name:              capability.Stream,
		Subjects:          []string{capability.SubjectPrefix + ">"},
		Retention:         jetstream.LimitsPolicy,
		MaxConsumers:      -1,
		MaxMsgs:           -1,
		MaxBytes:          capBucketMinBytes,
		Discard:           jetstream.DiscardNew,
		MaxAge:            maxAge,
		MaxMsgsPerSubject: 1,
		MaxMsgSize:        -1,
		Storage:           jetstream.FileStorage,
		Replicas:          1,
		Duplicates:        2 * time.Minute,
		DenyDelete:        true,
		AllowRollup:       true,
		AllowDirect:       true,
	}
}

// capBus starts a bus (embedded, or the binary bustest names), creates the
// cap bucket's stream from cfg with one entry in it, and returns a JetStream
// handle on it.
func capBus(t *testing.T, cfg jetstream.StreamConfig) jetstream.JetStream {
	t.Helper()
	srv := bustest.Start(t, bustest.Options{StoreDir: t.TempDir()})
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx := context.Background()
	if _, err := js.CreateStream(ctx, cfg); err != nil {
		t.Fatalf("create %s: %v", cfg.Name, err)
	}
	if _, err := js.Publish(ctx, capability.Subject("root.req-1"), []byte(`{"tier":"read"}`)); err != nil {
		t.Fatalf("put an entry: %v", err)
	}
	return js
}

func liveCapBucket(t *testing.T, js jetstream.JetStream) *jetstream.StreamInfo {
	t.Helper()
	s, err := js.Stream(context.Background(), capability.Stream)
	if err != nil {
		t.Fatalf("read %s: %v", capability.Stream, err)
	}
	return s.CachedInfo()
}

func quietLog() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

// The verifier raises an existing bucket's age to the operator's bound when
// the bucket has none or a shorter one, and changes nothing else: every other
// field reads back as it was, and the entry is still there.
func TestTheVerifierRaisesTheCapBucketsAge(t *testing.T) {
	const target = 10 * day
	for _, live := range []time.Duration{0, 7 * day} {
		t.Run(live.String(), func(t *testing.T) {
			js := capBus(t, capBucketAsProvisioned(live))
			before := liveCapBucket(t, js)
			if err := holdCapBucket(context.Background(), quietLog(), js, target); err != nil {
				t.Fatalf("holdCapBucket: %v", err)
			}
			after := liveCapBucket(t, js)
			if after.Config.MaxAge != target {
				t.Fatalf("max age %s, want %s", after.Config.MaxAge, target)
			}
			want := before.Config
			want.MaxAge = target
			if got := capBucketComparable(after.Config); !reflect.DeepEqual(got, capBucketComparable(want)) {
				t.Errorf("the edit moved another field:\n got %+v\nwant %+v", got, capBucketComparable(want))
			}
			if after.State.Msgs != 1 {
				t.Errorf("%d entries after the edit, want the 1 there before", after.State.Msgs)
			}
		})
	}
}

// An age at or past the bound is left alone (never lowered), and so is every
// bucket when the operator gave no bound.
func TestTheVerifierNeverLowersTheCapBucketsAge(t *testing.T) {
	for _, c := range []struct {
		name         string
		live, target time.Duration
	}{
		{"longer than the bound", 30 * day, 10 * day},
		{"at the bound", 10 * day, 10 * day},
		{"no bound given", 0, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			js := capBus(t, capBucketAsProvisioned(c.live))
			before := liveCapBucket(t, js)
			if err := holdCapBucket(context.Background(), quietLog(), js, c.target); err != nil {
				t.Fatalf("holdCapBucket: %v", err)
			}
			if after := liveCapBucket(t, js); !reflect.DeepEqual(capBucketComparable(after.Config), capBucketComparable(before.Config)) {
				t.Errorf("the bucket changed:\n got %+v\nwant %+v", after.Config, before.Config)
			}
		})
	}
}

// A bucket that no longer holds the limits the provision Job gives it is
// refused before the verifier serves, whatever the bound, and is not edited:
// the age stays where it was.
func TestTheVerifierRefusesACapBucketThatLostALimit(t *testing.T) {
	for _, c := range []struct {
		name   string
		tamper func(*jetstream.StreamConfig)
		want   string
	}{
		{"a republish", func(c *jetstream.StreamConfig) {
			c.RePublish = &jetstream.RePublish{Source: capability.SubjectPrefix + ">", Destination: "elsewhere.>"}
		}, "republish"},
		{"a source", func(c *jetstream.StreamConfig) {
			c.Sources = []*jetstream.StreamSource{{Name: "OTHER"}}
		}, "sources"},
		{"the deny on deletes dropped", func(c *jetstream.StreamConfig) { c.DenyDelete = false }, "deny_delete"},
		{"discard turned to old", func(c *jetstream.StreamConfig) { c.Discard = jetstream.DiscardOld }, "discard"},
		{"another subject", func(c *jetstream.StreamConfig) { c.Subjects = append(c.Subjects, "other.>") }, "subjects"},
		{"more than one value per key", func(c *jetstream.StreamConfig) { c.MaxMsgsPerSubject = 10 }, "max_msgs_per_subject"},
		{"a lower byte limit", func(c *jetstream.StreamConfig) { c.MaxBytes = 1024 }, "max_bytes"},
	} {
		t.Run(c.name, func(t *testing.T) {
			cfg := capBucketAsProvisioned(0)
			c.tamper(&cfg)
			js := capBus(t, cfg)
			err := holdCapBucket(context.Background(), quietLog(), js, 10*day)
			if !errors.Is(err, errCapBucketLimits) || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("holdCapBucket: %v, want %v naming %s", err, errCapBucketLimits, c.want)
			}
			if got := liveCapBucket(t, js).Config.MaxAge; got != 0 {
				t.Errorf("a refused bucket was edited: max age %s", got)
			}
		})
	}
}

// The limits as a table, including the ones a server won't let a live
// stream take on by update (a mirror), and the forms that pass: no byte
// limit, or a higher one.
func TestTheCapBucketsFixedLimits(t *testing.T) {
	for _, c := range []struct {
		name   string
		tamper func(*jetstream.StreamConfig)
		want   []string
	}{
		{"as provisioned", func(*jetstream.StreamConfig) {}, nil},
		{"no byte limit", func(c *jetstream.StreamConfig) { c.MaxBytes = -1 }, nil},
		{"a higher byte limit", func(c *jetstream.StreamConfig) { c.MaxBytes = 2 * capBucketMinBytes }, nil},
		{"a mirror", func(c *jetstream.StreamConfig) { c.Mirror = &jetstream.StreamSource{Name: "OTHER"} }, []string{"mirror"}},
		{"no byte limit set at all", func(c *jetstream.StreamConfig) { c.MaxBytes = 0 }, []string{"max_bytes"}},
		{"sealed", func(c *jetstream.StreamConfig) { c.Sealed = true }, []string{"sealed"}},
		{"two at once", func(c *jetstream.StreamConfig) {
			c.DenyDelete = false
			c.RePublish = &jetstream.RePublish{Source: ">", Destination: "x.>"}
		}, []string{"deny_delete", "republish"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			cfg := capBucketAsProvisioned(0)
			c.tamper(&cfg)
			if got := capBucketDrift(cfg); !reflect.DeepEqual(got, c.want) {
				t.Errorf("drift %q, want %q", got, c.want)
			}
		})
	}
}

// The bound the operator passes is read as a whole number of seconds from
// the floor up to the operator's highest bound; anything else is refused, and
// unset is no bound (no edit).
func TestTheCapBucketBoundIsRead(t *testing.T) {
	ok := map[string]time.Duration{
		"":         0,
		"604800":   7 * day,
		"864000":   10 * day,
		"31561200": capBucketMaxAge,
	}
	for v, want := range ok {
		got, err := capBucketTarget(func(string) string { return v })
		if err != nil || got != want {
			t.Errorf("%q: %s, %v; want %s", v, got, err, want)
		}
	}
	for _, v := range []string{"abc", "0", "-604800", "604799", "0604800", "604800s", " 604800", "31561201", "99999999999999999999"} {
		if got, err := capBucketTarget(func(string) string { return v }); err == nil {
			t.Errorf("%q: %s, want an error", v, got)
		} else if !strings.Contains(err.Error(), capBucketMaxAgeEnv) {
			t.Errorf("%q: %v, want it to name %s", v, err, capBucketMaxAgeEnv)
		}
	}
}

// The operator's highest bound: the dispatcher's year-long cap on the submit
// stream's retention, plus the CRD's 6-hour ceiling on the task deadline cap,
// plus the hour's margin. The operator's TestTheVerifiersCeilingIsTheHighestBound
// pins the same number from its side.
func TestTheVerifiersCeilingIsTheOperatorsHighestBound(t *testing.T) {
	if got := strconv.Itoa(int(capBucketMaxAge / time.Second)); got != "31561200" {
		t.Errorf("capBucketMaxAge is %s seconds, want 31561200", got)
	}
}

// bindStore holds the limits before it hands back a store: a bucket that
// lost one ends the bind at once (run exits 1, so the pod restarts and checks
// again), rather than being retried or served.
func TestTheBindRefusesACapBucketThatLostALimit(t *testing.T) {
	cfg := capBucketAsProvisioned(0)
	cfg.RePublish = &jetstream.RePublish{Source: capability.SubjectPrefix + ">", Destination: "elsewhere.>"}
	js := capBus(t, cfg)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	store, err := bindStore(ctx, quietLog(), js, make(chan struct{}), 10*day)
	if store != nil || !errors.Is(err, errCapBucketLimits) {
		t.Fatalf("bindStore: %v, %v; want %v", store, err, errCapBucketLimits)
	}
}

// And a healthy one is raised during the bind, before anything is served.
func TestTheBindRaisesTheCapBucketsAge(t *testing.T) {
	js := capBus(t, capBucketAsProvisioned(0))
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := bindStore(ctx, quietLog(), js, make(chan struct{}), 10*day); err != nil {
		t.Fatalf("bindStore: %v", err)
	}
	if got := liveCapBucket(t, js).Config.MaxAge; got != 10*day {
		t.Errorf("max age %s after the bind, want %s", got, 10*day)
	}
}

// A verifier whose update is denied (its grant not yet in the callout's
// map) still serves, with the age unchanged, and keeps retrying the raise
// until the grant arrives: here a reload adds it, and the retry then sets the
// age and stops.
func TestADeniedRaiseServesAndIsRetried(t *testing.T) {
	update := "$JS.API.STREAM.UPDATE." + capability.Stream
	users := func(deny []string) []*natsserver.User {
		return []*natsserver.User{
			{Username: "admin", Password: "admin"},
			{Username: "verifier", Password: "verifier", Permissions: &natsserver.Permissions{
				Publish:   &natsserver.SubjectPermission{Allow: []string{">"}, Deny: deny},
				Subscribe: &natsserver.SubjectPermission{Allow: []string{">"}},
			}},
		}
	}
	opts := &natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		JetStream: true, StoreDir: t.TempDir(), Users: users([]string{update})}
	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("nats server: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats server did not come up")
	}
	t.Cleanup(srv.Shutdown)
	jsAs := func(user string) jetstream.JetStream {
		nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo(user, user))
		if err != nil {
			t.Fatalf("connect as %s: %v", user, err)
		}
		t.Cleanup(nc.Close)
		js, err := jetstream.New(nc, jetstream.WithDefaultTimeout(time.Second))
		if err != nil {
			t.Fatalf("jetstream: %v", err)
		}
		return js
	}
	admin, verifier := jsAs("admin"), jsAs("verifier")
	if _, err := admin.CreateStream(context.Background(), capBucketAsProvisioned(0)); err != nil {
		t.Fatalf("create: %v", err)
	}

	if err := holdCapBucket(context.Background(), quietLog(), verifier, 10*day); err != nil {
		t.Fatalf("a denied raise: holdCapBucket = %v, want nil (serve)", err)
	}
	if got := liveCapBucket(t, admin).Config.MaxAge; got != 0 {
		t.Fatalf("a denied raise set the age to %s", got)
	}

	old := capBucketRetryInterval
	capBucketRetryInterval = 50 * time.Millisecond
	t.Cleanup(func() { capBucketRetryInterval = old })
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { keepRaisingCapBucket(ctx, quietLog(), verifier, 10*day); close(done) }()
	select {
	case <-done:
		t.Fatal("the retry stopped while the raise was still denied")
	case <-time.After(2500 * time.Millisecond):
	}

	reloaded := *opts
	reloaded.Users = users(nil)
	if err := srv.ReloadOptions(&reloaded); err != nil {
		t.Fatalf("reload: %v", err)
	}
	select {
	case <-done:
	case <-time.After(15 * time.Second):
		t.Fatal("the retry never set the age after the grant arrived")
	}
	if got := liveCapBucket(t, admin).Config.MaxAge; got != 10*day {
		t.Errorf("max age %s after the retry, want %s", got, 10*day)
	}
}

// The retry has nothing to do with no bound, or with an age already at it.
func TestTheRaiseRetryStopsWhenThereIsNothingToDo(t *testing.T) {
	js := capBus(t, capBucketAsProvisioned(30*day))
	for _, target := range []time.Duration{0, 10 * day} {
		done := make(chan struct{})
		go func() { keepRaisingCapBucket(context.Background(), quietLog(), js, target); close(done) }()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatalf("target %s: the retry kept going on a bucket already at its age", target)
		}
	}
}
