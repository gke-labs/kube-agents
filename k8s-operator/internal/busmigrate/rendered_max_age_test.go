package busmigrate

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// A policy that keeps a wider max_age keeps the snapshot's own when it is
// longer than the render's, and keeps none when the snapshot has none (an age
// not yet set); any other policy, and a shorter snapshot, take the render's.
func TestWidenedMaxAge(t *testing.T) {
	t.Parallel()
	const week = 7 * 24 * time.Hour
	for _, c := range []struct {
		name               string
		snapshot, rendered time.Duration
		keepWider          bool
		want               time.Duration
	}{
		{"a policy that does not keep wider takes the render", 0, week, false, week},
		{"a policy that does not keep wider lowers a wider snapshot", 2 * week, week, false, week},
		{"no age on the snapshot is left unset", 0, week, true, 0},
		{"a wider snapshot is kept", 2 * week, week, true, 2 * week},
		{"a narrower snapshot takes the render", time.Hour, week, true, week},
		{"no age in the render is no age", 2 * week, 0, true, 0},
	} {
		if got := widenedMaxAge(c.snapshot, c.rendered, c.keepWider); got != c.want {
			t.Errorf("%s: widenedMaxAge(%s, %s, %v) = %s, want %s", c.name, c.snapshot, c.rendered, c.keepWider, got, c.want)
		}
	}
}

// A stream whose policy keeps a wider max_age is restored with the
// snapshot's own when it is wider, and the fit check and read-back hold it
// to that age, not the render's: a snapshot from a bucket with no age yet,
// holding entries older than the render, is restored whole rather than
// refused, and a bucket whose age was raised above the render keeps it.
func TestARestoreKeepsAWiderMaxAgeWhenThePolicySaysSo(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		name     string
		snapshot time.Duration
	}{
		{"no age on the snapshot", 0},
		{"an age above the render's", 10 * time.Minute},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			meta, data := snapshotTasks(t)
			if meta.State.Msgs == 0 || meta.State.FirstTime.IsZero() {
				t.Fatal("the seed has no oldest message")
			}
			meta.Config.MaxAge = c.snapshot
			policy := policyOf(meta.Config)
			policy.MaxAge = 3 * time.Minute // at least the stream's 2m duplicate window
			policy.KeepWiderMaxAge = true
			// Taken four minutes after the oldest message: past the render's
			// age, which a policy that does not keep wider refuses.
			meta.TakenAt = meta.State.FirstTime.Add(4 * time.Minute)
			err, _, nc := restoreTasksUnder(t, meta, data, policy)
			if err != nil {
				t.Fatalf("err = %v, want the stream restored with the snapshot's max_age", err)
			}
			js, _ := nc.JetStream()
			info, err := js.StreamInfo("TASKS")
			if err != nil {
				t.Fatal(err)
			}
			if info.Config.MaxAge != c.snapshot {
				t.Errorf("restored max_age %s, want the snapshot's %s", info.Config.MaxAge, c.snapshot)
			}
			if info.State.Msgs != meta.State.Msgs {
				t.Errorf("restored %d messages, want the snapshot's %d", info.State.Msgs, meta.State.Msgs)
			}
		})
	}
}

// A forward restore pod run again over a stream it already restored with a
// wider max_age, kept from the snapshot, takes it as done, rather than
// deleting and restoring it again because the stream's age is not the
// render's.
func TestARestoreRunAgainKeepsAStreamItRestoredWithAWiderMaxAge(t *testing.T) {
	// Serial: starts a 3-server cluster via clusterOf, which frees route ports before nats-server binds them.
	meta, data := snapshotTasks(t)
	meta.Config.MaxAge = 10 * time.Minute
	policy := policyOf(meta.Config)
	policy.MaxAge = 3 * time.Minute
	policy.KeepWiderMaxAge = true
	dir, run := stageTasks(t, meta, data, policy)
	base := t.TempDir()
	s0 := startServer(t, "a2a-nats-0", filepath.Join(base, "0"), 16251)
	s1 := startServer(t, "a2a-nats-1", filepath.Join(base, "1"), 16252)
	s2 := startServer(t, "a2a-nats-2", filepath.Join(base, "2"), 16253)
	defer shutdown(s2, s1, s0)
	nc, err := nats.Connect(s1.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ctx := context.Background()
	js, _ := nc.JetStream()
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(250 * time.Millisecond) {
		if _, err := js.AccountInfo(); err == nil {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the cluster's JetStream never came up: %v", err)
		}
	}
	if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3); err != nil {
		t.Fatalf("first run: %v", err)
	}
	info, err := streamInfo(ctx, nc, "TASKS")
	if err != nil {
		t.Fatal(err)
	}
	if info.Config.MaxAge != meta.Config.MaxAge {
		t.Fatalf("first run restored max_age %s, want the snapshot's %s", info.Config.MaxAge, meta.Config.MaxAge)
	}
	sub, err := nc.SubscribeSync("$JS.API.STREAM.RESTORE.>")
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if _, _, err := restoreAll(ctx, nc, []string{"TASKS"}, dir, run, 3); err != nil {
		t.Fatalf("second run: %v", err)
	}
	// Exact only while restoreAll publishes on nc; a separate connection would race Flush.
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	got, _, err := sub.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if got != 0 {
		t.Errorf("the second run sent %d RESTORE requests for a stream already restored with the snapshot's wider max_age", got)
	}
}
